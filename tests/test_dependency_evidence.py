"""Unit tests for dependency_evidence.py: which tracked files count, the manifests and configuration files, secret
blanking, the statements and picked lines per language, the fit to both of the request's limits and the same bytes
for the same checkout. Code is read by its tree-sitter grammar, which the CodeBoarding release the action installs
brings, so these run with that release installed."""

import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import dependency_evidence  # noqa: E402


# The fixture's git reads no configuration of the machine it runs on (a global excludes file, autocrlf).
_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _checkout(files: dict, root: Path) -> Path:
    """A git checkout at `root` whose index holds `files` (text, or bytes as they are) and whatever else is
    already at `root` and not ignored."""
    subprocess.run(["git", "init", "-q", str(root)], check=True, env=_GIT_ENV)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, env=_GIT_ENV)
    return root


def _statements(name: str, text: str) -> list[list]:
    return dependency_evidence._program(name, text)[0]


def _lines(name: str, text: str) -> list[list]:
    return dependency_evidence._program(name, text)[1]


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"

    def test_tracked_paths_manifests_and_what_is_left_out(self):
        manifests = [
            "Directory.Packages.props",
            "app/build.gradle.kts",
            "app/gradle.properties",
            "app/gradle/libs.versions.toml",
            "package.json",
            "packages.lock.json",
            "poetry.lock",
            "pom.xml",
            "pyproject.toml",
            "requirements-dev.txt",
            "src/App/App.csproj",
            "tsconfig.base.json",
            "uv.lock",
            "web/package-lock.json",
            "web/yarn.lock",
        ]
        others = ["README.md", "src/data.json", "deploy.cfg", "src/types.d.ts", "web/app.min.js", "docs/x.py"]
        others += ["a/build/lib/a.py", "src/com/acme/build/B.java", "examples/demo/pyproject.toml"]
        # Step files send their install lines, which these have none of.
        others += [".circleci/config.yml", ".github/workflows/ci.yml", "Dockerfile.dev", "Jenkinsfile", "run.sh"]
        others.append("deep/.github/workflows/not-ci.yml")  # workflows count only where GitHub reads them
        # A test path sends only its path, whatever the file; an example's lockfile is no product's.
        others += ["tests/package.json", "tests/fixtures/app/package-lock.json", "src/Orders.Tests/packages.lock.json"]
        others += ["web/e2e/yarn.lock", "pkg/bench/poetry.lock", "examples/demo/uv.lock"]
        vendored = ["node_modules/n/index.js", "vendor/v.py", ".venv/x.py", "dist/index.js", "a/dist/b.js"]
        vendored += ["third_party/t/package.json", "pkg/site-packages/s.py", "bower_components/b.js", "venv/v.py"]
        files = {name: "{}" for name in manifests + others + vendored}
        files["tests/test_a.py"] = "import x\n"
        files["back\\slash.py"] = "import y\n"  # no path the evidence carries has a backslash
        files["binary.py"] = b"\xff\xfe"
        root = _checkout(files, self.root)
        (root / "link.py").symlink_to(root / "README.md")
        (root / "linked").symlink_to(root / "src", target_is_directory=True)
        subprocess.run(["git", "-C", str(root), "add", "link.py", "linked"], check=True, env=_GIT_ENV)
        (root / "untracked.py").write_text("import x\n")
        evidence = dependency_evidence.collect(root)
        self.assertEqual(evidence["paths"], sorted(manifests + others + ["tests/test_a.py"]))
        self.assertEqual(sorted(evidence["manifests"]), sorted(manifests + ["examples/demo/pyproject.toml"]))
        self.assertEqual((evidence["left_out"], evidence["statements"], evidence["lines"]), ([], {}, {}))
        self.assertEqual(
            list(evidence), ["paths", "manifests", "statements", "lines", "left_out"], "no version of its own"
        )

    def test_setup_py_at_any_depth_sends_its_path_and_nothing_else(self):
        # Its path marks a Python project; only running it would read what it declares.
        files = {"setup.py": "import setuptools\n", "pkg/setup.py": "from setuptools import setup\n"}
        files |= {"my_setup.py": "import x\n", "setup.pyi": "import y\n"}
        evidence = dependency_evidence.collect(_checkout(files, self.root))
        self.assertEqual(evidence["paths"], sorted(files))
        self.assertEqual(evidence["statements"], {"my_setup.py": [[1, "import x"]]})
        self.assertEqual((evidence["manifests"], evidence["left_out"]), ({}, []))

    def test_a_path_the_service_would_refuse_is_skipped_as_if_absent(self):
        # A path this long cannot be made on every file system, so the rule collect applies is asked directly.
        longest = "a/" * 2047 + "bc"
        self.assertEqual(len(longest), dependency_evidence.MAX_PATH_CHARS)
        self.assertTrue(dependency_evidence.carried(longest))
        self.assertTrue(dependency_evidence.carried("src/a.py"))
        for name in (longest + "d", "back\\slash.py", "", "/a.py", "a//b.py", "./a.py", "a/../b.py", "a/"):
            self.assertFalse(dependency_evidence.carried(name), name)
        root = _checkout({"back\\slash.py": "import y\n", "a.py": "import x\n"}, self.root)
        with mock.patch.object(dependency_evidence, "MAX_PATH_CHARS", 4):
            evidence = dependency_evidence.collect(root)
        self.assertEqual((evidence["paths"], evidence["statements"]), (["a.py"], {"a.py": [[1, "import x"]]}))

    def test_a_manifest_or_program_over_its_limit_is_a_path_left_out_and_never_read_whole(self):
        big_import = "import " + "x" * 20 + "\n"
        files = {"package-lock.json": "x" * 20, "package.json": "{}", "big.py": big_import, "small.py": "import y\n"}
        files |= {"Dockerfile": "RUN pip install " + "x" * 20, "tests/big_test.py": big_import}
        root = _checkout(files, self.root)
        with (
            mock.patch.object(dependency_evidence, "MAX_MANIFEST_BYTES", 10),
            mock.patch.object(dependency_evidence, "MAX_PROGRAM_BYTES", 10),
            mock.patch.object(dependency_evidence, "_utf8", wraps=dependency_evidence._utf8) as read,
        ):
            evidence = dependency_evidence.collect(root)
        self.assertEqual(evidence["paths"], sorted(files))
        left_out = ["Dockerfile", "big.py", "package-lock.json"]
        self.assertEqual(evidence["left_out"], left_out, "a test path sends nothing")
        self.assertEqual(
            (evidence["manifests"], evidence["statements"]), ({"package.json": "{}"}, {"small.py": [[1, "import y"]]})
        )
        kept = {call.args[0].name: call.kwargs["keep"] for call in read.call_args_list}
        self.assertEqual([kept[name] for name in ("package-lock.json", "big.py", "Dockerfile")], [False] * 3)

    def test_the_request_fits_both_limits_as_sent_escaping_included(self):
        # Each quote is two bytes in the evidence and four once the evidence is a string inside the request.
        evidence = {"paths": ["package.json"], "manifests": {"package.json": '"' * 1000}}
        evidence |= {"statements": {}, "lines": {}, "left_out": []}

        def within(candidate: dict) -> bool:
            return dependency_evidence.fits({"dependency-evidence.json": json.dumps(candidate, separators=(",", ":"))})

        alone = len(json.dumps(evidence, separators=(",", ":")))
        with mock.patch.object(dependency_evidence, "MAX_JSON_BYTES", alone + 100):
            self.assertEqual(dependency_evidence.fit(evidence, within)["left_out"], ["package.json"])
        with mock.patch.object(dependency_evidence, "MAX_JSON_BYTES", 2 * alone + 100):
            self.assertIs(dependency_evidence.fit(evidence, within), evidence)
            with mock.patch.object(dependency_evidence, "MAX_COMPRESSED_BYTES", 10):
                self.assertEqual(dependency_evidence.fit(evidence, within)["left_out"], ["package.json"])

    def test_a_file_whose_statements_cannot_be_read_is_left_out_and_the_rest_is_sent(self):
        root = _checkout({"A.java": "import a.B;\n", "b.py": "import c\n"}, self.root)
        with mock.patch.object(dependency_evidence, "_jvm", side_effect=IndexError("a scanner bug")):
            evidence = dependency_evidence.collect(root)
        self.assertEqual((evidence["paths"], evidence["left_out"]), (["A.java", "b.py"], ["A.java"]))
        self.assertEqual(evidence["statements"], {"b.py": [[1, "import c"]]})

    def test_manifest_and_statement_text_keep_their_line_ends_and_byte_order_mark(self):
        root = _checkout(
            {
                "package.json": b'\xef\xbb\xbf{\r\n  "name": "a"\r\n}\r\n',
                "a.ts": b'\xef\xbb\xbfimport {\r\n  x,\r\n} from "y";\r\n',
                "b.py": b"from y import (\r\n    x,\r\n)\r\n",
            },
            self.root,
        )
        evidence = dependency_evidence.collect(root)
        self.assertEqual(evidence["manifests"], {"package.json": '\ufeff{\r\n  "name": "a"\r\n}\r\n'})
        self.assertEqual(
            evidence["statements"],
            {"a.ts": [[1, 'import {\r\n  x,\r\n} from "y";']], "b.py": [[1, "from y import (\r\n    x,\r\n)"]]},
        )

    def test_a_line_ends_at_crlf_lf_or_a_lone_cr_in_every_language(self):
        # \r\r\n is what an autocrlf round trip can leave: a lone \r, then \r\n, so two line ends.
        cases = {
            "m.py": ("import a\r# x\r\r\nfrom c import (d,\r  e)\nimport f", [1, 4, 6]),
            "broken.py": ("def (\rimport a\r\r\nimport b", [2, 4]),
            "m.ts": ('// import x from "no"\rimport a from "b"\r\r\nrequire("c")', [2, 4]),
            "M.java": ("package a;\r// import no.X;\r\r\nimport b.C;", [1, 4]),
            "M.kt": ("package a\rval s = 1\r\r\nimport b.C", [1, 4]),
            "M.cs": ("#if X\rusing A;\r\r\n#endif\nnamespace B;", [2, 5]),
            "run.sh": ("set -e\rpip install \\\r  a\r\r\nnpm ci", [2, 5]),
        }
        texts = {
            "m.py": ["import a", "from c import (d,\r  e)", "import f"],
            "broken.py": ["import a", "import b"],
            "m.ts": ['import a from "b"', 'require("c")'],
            "M.java": ["package a;", "import b.C;"],
            "M.kt": ["package a", "import b.C"],
            "M.cs": ["using A;", "namespace B;"],
            "run.sh": ["pip install \\\r  a", "npm ci"],
        }
        for name, (text, lines) in cases.items():
            with self.subTest(name):
                self.assertEqual(_statements(name, text), [list(pair) for pair in zip(lines, texts[name])])

    def test_the_same_checkout_gives_the_same_bytes_and_no_statement_no_key(self):
        root = _checkout({"b.ts": "import x from 'y'\n", "a.py": "x = 1\n", "c.min.js": "require('z')"}, self.root)
        first, second = dependency_evidence.collect(root), dependency_evidence.collect(root)
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))
        self.assertEqual(first["statements"], {"b.ts": [[1, "import x from 'y'"]]})


class StatementTests(unittest.TestCase):
    def test_python_imports_anywhere_with_their_exact_text(self):
        text = (
            "import os, sys  # why\n"
            "from a.b import (c,\n"
            "    d)\n"
            "def f():\n"
            "    from . import rel\n"
            "    if x:\n"
            "        import inner\n"
            's = """\nimport not_one\n"""\n'
            'x = "é"; import after\n'
            "try:\n    import maybe\nexcept ImportError:\n    pass\n"
        )
        self.assertEqual(
            _statements("m.py", text),
            [
                [1, "import os, sys"],
                [2, "from a.b import (c,\n    d)"],
                [5, "from . import rel"],
                [7, "import inner"],
                [11, "import after"],
                [13, "import maybe"],
            ],
        )

    def test_python_that_does_not_parse_is_read_a_line_at_a_time(self):
        text = 'print "two"\nimport legacy\n  from x import y  \nfromage = 1\nimportant = 2\n# import no\n'
        text += "\x0cimport no\nimport kept\xa0\n"  # only spaces and tabs are trimmed
        self.assertEqual(
            _statements("old.py", text), [[2, "import legacy"], [3, "from x import y"], [8, "import kept\xa0"]]
        )

    def test_typescript_statements_and_calls_never_in_comments_or_strings(self):
        text = "\n".join(
            [
                '// import a from "c1"',
                '/* import b from "c2" */',
                'import def, { a, b as c } from "@acme/x";',
                "import type { T } from 'types'",
                'import "side-effect";',
                "import {\n  m,\n} from 'multi';",
                'export * from "r1";',
                'export * as ns from "r2"',
                'export { q } from "r3";',
                "export const z = 1;",
                "const s = \"import f from 'nope'\";",
                "const t = `require('tmpl') ${require('hole')}`;",
                'const r = /import x from "re"/g, d = a / b / c;',
                "const y = require('cjs');",
                "const lazy = await import('dyn');",
                "import x = require('tsreq');",
                "obj.require('nope'); import.meta.url; require(name);",
                'import data from "./data.json" with { type: "json" };',
                "<p>Don't import a from 'jsx'</p>",
            ]
        )
        self.assertEqual(
            _statements("a.tsx", text),
            [
                [3, 'import def, { a, b as c } from "@acme/x";'],
                [4, "import type { T } from 'types'"],
                [5, 'import "side-effect";'],
                [6, "import {\n  m,\n} from 'multi';"],
                [9, 'export * from "r1";'],
                [10, 'export * as ns from "r2"'],
                [11, 'export { q } from "r3";'],
                [14, "require('hole')"],
                [16, "require('cjs')"],
                [17, "import('dyn')"],
                [18, "import x = require('tsreq');"],
                [20, 'import data from "./data.json" with { type: "" };'],
            ],
        )

    def test_java_and_kotlin_packages_and_imports(self):
        java = (
            "package io.acme.d;\n\nimport java.util.List;\nimport static io.acme.Util.helper;\n"
            "import io.acme.x.*; import io.acme.y.Z;\n/* import io.fake.A; */\n"
            'class D { String s = "import io.fake.B;"; String t = """\nimport io.fake.C;\n"""; }\n'
        )
        self.assertEqual(
            _statements("D.java", java),
            [
                [1, "package io.acme.d;"],
                [3, "import java.util.List;"],
                [4, "import static io.acme.Util.helper;"],
                [5, "import io.acme.x.*;"],
                [5, "import io.acme.y.Z;"],
            ],
        )
        kotlin = (
            '@file:JvmName("E")\npackage io.acme.e\n\nimport io.acme.f.G as H\nimport io.acme.k.*\n'
            'val s = "import io.fake.S ${"in"} x"\nval r = """\nimport io.fake.R\n"""\nval x = a.package\n'
            "/* outer /* inner */ import io.fake.Nested */\n"
        )
        self.assertEqual(
            _statements("E.kt", kotlin),
            [[2, "package io.acme.e"], [4, "import io.acme.f.G as H"], [5, "import io.acme.k.*"]],
        )

    def test_csharp_namespaces_and_using_directives_only(self):
        text = (
            "global using System.Text;\nusing static System.Math;\nusing Alias = Acme.Client.Thing<int>;\n"
            "using Acme.Orders;\n#region Don't\nnamespace Acme.App {\n  namespace Inner;\n"
            "  class C { void M() { using (var x = y) {} using var z = w; using Stream f = g;\n"
            '    var s = $"using Fake; {(a ? "x" : "y")} done"; var v = @"using ""Fake2"";"; } }\n}\n'
        )
        self.assertEqual(
            _statements("C.cs", text),
            [
                [1, "global using System.Text;"],
                [2, "using static System.Math;"],
                [3, "using Alias = Acme.Client.Thing<int>;"],
                [4, "using Acme.Orders;"],
                [6, "namespace Acme.App"],
                [7, "namespace Inner;"],
            ],
        )

    def test_step_files_send_their_install_lines_with_continuations(self):
        dockerfile = (
            "FROM python:3.12\n"
            "RUN apt-get update && \\\n"
            "    pip install -r requirements.txt \\\n"
            "      --no-cache-dir \\\n"
            "    && rm -rf /root/.cache\n"
            "RUN pipeline run && uvicorn app:main\n"
            "  RUN npm ci   \n"
            "RUN dotnet restore \\"
        )
        self.assertEqual(
            _statements("docker/Dockerfile.prod", dockerfile),
            [
                [3, "    pip install -r requirements.txt \\\n      --no-cache-dir \\\n    && rm -rf /root/.cache"],
                [7, "  RUN npm ci   "],
                [8, "RUN dotnet restore \\"],
            ],
        )
        workflow = "steps:\n  - run: |\n      uv sync\n      pnpm i\n  - uses: actions/checkout@v4\n"
        self.assertEqual(_statements(".github/workflows/ci.yml", workflow), [[3, "      uv sync"], [4, "      pnpm i"]])


class LinesTests(unittest.TestCase):
    def test_an_address_literal_is_a_string_of_3_to_2048_characters_with_a_slash_or_a_dotted_name(self):
        address = dependency_evidence.ADDRESS_LITERAL
        for value in ("https://api.stripe.com/v1", "/api", "api/[controller]", "a/b", "api.stripe.com"):
            self.assertRegex(value, address)
        for value in ("health_report.json", "orders-api.internal", "a.b", "/" + "x" * 2047):
            self.assertRegex(value, address)
        for value in ("/a", "a b/c", "/" + "x" * 2048, "v1.2", "1.5", "e.g.", "orders", "a.", ".env", "x\t/y"):
            self.assertNotRegex(value, address)

    def test_address_literals_in_every_language_never_in_comments(self):
        cases = {
            "a.py": (
                '# fetch("/api/comment")\nURL = "https://api.stripe.com/v1/charges"\nname = "a b/c"\n'
                's = """\n/api/doc\n"""\nf = f"{base}/api/{{x}}"\nshort = "/a"\nfile = b"health.json"\n',
                [
                    [2, 'URL = "https://api.stripe.com/v1/charges"'],
                    [7, 'f = f"{base}/api/{{x}}"'],
                    [9, 'file = b"health.json"'],
                ],
            ),
            "a.ts": (
                "// fetch('/api/comment')\n/* '/api/block' */\nconst a = '/api/orders';\n"
                'const b = `${base}/api/x/${id}`;\nconst r = /a\\/b/g;\nconst c = "plain";\n',
                [[3, "const a = '/api/orders';\nconst b = `${base}/api/x/${id}`;"]],
            ),
            "A.java": (
                '// "/api/comment"\nclass A { String a = "/api/orders"; String b = """\n  /api/block\n  """; }\n',
                [[2, 'class A { String a = "/api/orders"; String b = """']],
            ),
            "A.kt": (
                '/* "/api/c" */\nval a = "$base/api/orders"\nval b = """api.stripe.com"""\n',
                [[2, 'val a = "$base/api/orders"\nval b = """api.stripe.com"""']],
            ),
            "A.cs": (
                '// "/api/comment"\nvar a = $"{baseUrl}/api/orders/{id}";\nvar b = @"health_report.json";\n'
                'var c = """/raw/x""";\nvar d = "no";\n',
                [[2, 'var a = $"{baseUrl}/api/orders/{id}";\nvar b = @"health_report.json";\nvar c = """/raw/x""";']],
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), expected)

    def test_a_decorator_annotation_or_attribute_picks_its_strings_and_its_declaration(self):
        cases = {
            "a.py": (
                '@router.get("{id}")\n@requires_auth\nasync def get(id):\n    pass\n\n'
                "class V:\n    @app.route(\n        'x',\n        methods=['POST'],\n    )\n    def post(self):\n        pass\n"
                "@dataclass\nclass D:\n    pass\n",
                [[1, '@router.get("{id}")\n@requires_auth\nasync def get(id):']]
                + [[7, "    @app.route(\n        'x',\n        methods=['POST'],\n    )\n    def post(self):"]],
            ),
            "a.ts": (
                "@Controller('orders')\n@Injectable()\nexport class Orders {\n  @Get(':id') find() {}\n  @Input() x;\n}\n",
                [[1, "@Controller('orders')\n@Injectable()\nexport class Orders {\n  @Get(':id') find() {}"]],
            ),
            "A.java": (
                '@RestController\n@RequestMapping("api")\npublic class A {\n  @GetMapping(value = "{id}")\n  @Override\n'
                "  public String get() { return null; }\n}\n",
                [
                    [
                        1,
                        '@RestController\n@RequestMapping("api")\npublic class A {\n  @GetMapping(value = "{id}")\n  @Override\n'
                        "  public String get() { return null; }",
                    ]
                ],
            ),
            "A.kt": (
                '@file:JvmName("A")\npackage a\n\n@GetMapping("x") fun get() = 1\n',
                [[1, '@file:JvmName("A")\npackage a'], [4, '@GetMapping("x") fun get() = 1']],
            ),
            "A.cs": (
                '[ApiController]\n[Route("api/[controller]")]\n[Authorize]\npublic class OrdersController\n{\n'
                '    [HttpGet("{id}")] public Order Get([FromQuery("q")] string q) => null;\n    var x = a[Index("no")];\n}\n',
                [
                    [1, '[ApiController]\n[Route("api/[controller]")]\n[Authorize]\npublic class OrdersController'],
                    [6, '    [HttpGet("{id}")] public Order Get([FromQuery("q")] string q) => null;'],
                ],
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), expected)

    def test_a_decorator_pick_covers_the_whole_run_above_its_declaration_whichever_line_holds_the_string(self):
        cases = {
            "R.java": (
                'public class R {\n  @GET\n  @Path("{id}")\n  public Order get() { return null; }\n}\n',
                [[2, '  @GET\n  @Path("{id}")\n  public Order get() { return null; }']],
            ),
            "first.py": (
                '@router.get("/orders/{id}")\n@login_required\n@cache\ndef get(id):\n    pass\n',
                [[1, '@router.get("/orders/{id}")\n@login_required\n@cache\ndef get(id):']],
            ),
            "last.py": (
                'x = 1\n@login_required\n@cache\n@router.get("/orders/{id}")\ndef get(id):\n    pass\n',
                [[2, '@login_required\n@cache\n@router.get("/orders/{id}")\ndef get(id):']],
            ),
            "A.cs": (
                'public class OrdersController\n{\n    [HttpGet]\n    [Authorize]\n    [Route("{id}")]\n'
                "    public Order Get(int id) => null;\n}\n",
                [[3, '    [HttpGet]\n    [Authorize]\n    [Route("{id}")]\n    public Order Get(int id) => null;']],
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), expected)

    def test_a_run_of_up_to_twelve_lines_is_one_item_with_its_string_in_every_language(self):
        responses = "".join(f"    [ProducesResponseType({code})]\n" for code in (200, 404, 401))
        controller = f'public class OrdersController\n{{\n    [HttpGet("{{id}}")]\n{responses}    [Authorize]\n'
        controller += "    public Order Get(int id) => null;\n}\n"
        spring = '@GetMapping(value = "/orders/{id}")\n@Operation(\n  summary = "One",\n  tags = {"orders"}\n)\n'
        spring += '@ApiResponse(responseCode = "200")\n@ApiResponse(responseCode = "404")\n@PreAuthorize("x")\n'
        cases = {
            "A.cs": (controller, 3, 8),
            "A.java": (spring + "public Order get() { return null; }\n", 1, 9),
            "A.kt": (spring + "fun get(): Order = TODO()\n", 1, 9),
            "a.ts": ("class A {\n@Get('/orders/:id')\n" + "@UseGuards(A)\n" * 10 + "find() {}\n}\n", 2, 13),
            "a.py": ('@router.get("/orders/{id}")\n' + "@cache\n" * 10 + "def get(id):\n    pass\n", 1, 12),
        }
        for name, (text, first, last) in cases.items():
            with self.subTest(name):
                lines = text.split("\n")
                self.assertEqual(_lines(name, text), [[first, "\n".join(lines[first - 1 : last])]])

    def test_a_run_longer_than_twelve_lines_sends_the_strings_own_pick_and_the_declaration(self):
        # Each as its text, the run's first line, the string's own pick's lines and the declaration's line.
        cs = 'class A\n{\n    [HttpGet("{id}")]\n' + "    [X]\n" * 11 + "    public Order Get() => null;\n}\n"
        java = (
            "class A {\n  @X\n" + '  @GetMapping(\n    value = "/{id}"\n  )\n' + "  @X\n" * 8 + "  Order get() {}\n}\n"
        )
        python = "@x\n" + '@router.get(\n    "/{id}",\n)\n' + "@x\n" * 8 + "def get(id):\n    pass\n"
        cases = {"A.cs": (cs, 3, 3, 3, 15), "A.java": (java, 2, 3, 5, 14), "a.py": (python, 1, 2, 4, 13)}
        for name, (text, run, first, last, declaration) in cases.items():
            with self.subTest(name):
                lines = text.split("\n")
                self.assertEqual(declaration - run + 1, dependency_evidence.MAX_RUN_LINES + 1)
                expected = [[first, "\n".join(lines[first - 1 : last])], [declaration, lines[declaration - 1]]]
                self.assertEqual(_lines(name, text), expected)

    def test_a_pick_never_starts_below_its_own_first_line(self):
        text = '@app.get(\n    "/x",\n    description="""\n' + "    text\n" * 14 + '""",\n)\n' + "@x\n" * 2
        text += "def get():\n    pass\n"
        lines = text.split("\n")
        self.assertEqual(
            _lines("a.py", text),
            [[1, "\n".join([*lines[:3], "    ", "", "", ""])], [22, "def get():"]],
            "the docstring's pick, lines 3 to 7, starts with it, not at line 13, 4 lines before its end; its words are"
            " not a shape the service reads, so they are blanked",
        )

    def test_a_line_over_2000_characters_is_never_picked_and_its_file_is_left_out(self):
        long = "data = '/" + "x" * 1991 + "'"
        self.assertEqual(len(long), dependency_evidence.MAX_LINE_CHARS + 1)
        text = f"u = '/api/one'\n\n{long}\n\nv = '/api/two'\nfetch(\n  '/api/three',\n  {'y' * 1999})\n"
        self.assertEqual(
            dependency_evidence._program("a.py", text)[1:], ([[1, "u = '/api/one'"], [5, "v = '/api/two'"]], True)
        )
        at_the_limit = "data = '/" + "x" * 1990 + "'"
        self.assertEqual(dependency_evidence._program("a.py", at_the_limit + "\n")[1:], ([[1, at_the_limit]], False))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        evidence = dependency_evidence.collect(_checkout({"a.py": text, "b.py": "w = '/api/w'\n"}, Path(tmp.name)))
        self.assertEqual(
            evidence["lines"], {"a.py": [[1, "u = '/api/one'"], [5, "v = '/api/two'"]], "b.py": [[1, "w = '/api/w'"]]}
        )
        self.assertEqual(evidence["left_out"], ["a.py"])

    def test_picked_lines_and_statements_are_sent_with_their_secrets_blanked(self):
        cases = {
            "db.py": (
                'engine = connect("postgres://admin:pw@db:5432/app")\n',
                'engine = connect("postgres://db:5432/app")',
            ),
            "a.ts": (
                'fetch(\'/api/orders\', {\n  headers: { "Authorization": "Bearer abc.def" },\n});\n',
                'fetch(\'/api/orders\', {\n  headers: { "Authorization": "" },\n});',
            ),
            "A.cs": (
                'var c = GetConnectionString("Default") ?? "Server=db;Password=pw;";\n',
                'var c = GetConnectionString("Default") ?? "Server=";',
            ),
            "Kafka.java": (
                'String jaas = "a.b.PlainLoginModule required username=\\"u\\" password=\\"pw\\";"; var h = "kafka.internal";\n',
                'String jaas = ""; var h = "kafka.internal";',
            ),
            "A.kt": (
                'val dsn = "https://abc123@o1.ingest.sentry.io/42"\n',
                'val dsn = "https://o1.ingest.sentry.io/42"',
            ),
            "Dockerfile": (
                "RUN curl -H 'Authorization: Bearer t0k' https://x/y\n",
                "RUN curl -H 'Authorization: ' https://x/y",
            ),
        }
        for name, (text, line) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, line]])
        dockerfile = "RUN npm config set //registry.npmjs.org/:_authToken=npm_abc && npm ci\n"
        self.assertEqual(
            _statements("Dockerfile", dockerfile),
            [[1, "RUN npm config set //registry.npmjs.org/:_authToken= && npm ci"]],
        )
        install = "pip install git+https://bot:ghp_x@github.com/acme/tools.git\n"
        self.assertEqual(_statements("ci.sh", install), [[1, "pip install git+https://github.com/acme/tools.git"]])

    def test_the_argument_after_a_secret_flag_and_a_user_flag_s_password_are_blanked_in_text_and_exec_forms(self):
        # Each line is picked by its address; a Dockerfile's exec form and a shell line are text, not code.
        cases = {
            "Dockerfile": (
                'CMD ["app", "--password", "x", "--api-key=k", "--url", "https://x/y"]\n',
                'CMD ["app", "--password", "", "--api-key=", "--url", "https://x/y"]',
            ),
            "curl.dockerfile": (
                'CMD ["curl", "--user", "u:p", "https://x/y"]\n',
                'CMD ["curl", "--user", "u:", "https://x/y"]',
            ),
            "ci.sh": (
                "curl -u bot:pw https://x/y && curl --user=bot:pw https://x/z && curl -ubot:pw https://x/w\n",
                "curl -u bot: https://x/y && curl --user=bot: https://x/z && curl -ubot: https://x/w",
            ),
            "quoted.sh": (
                "curl -u \"bot:correct horse battery staple\" https://x/y && curl --user 'bot:a b' https://x/z"
                ' && curl -u"bot:x" https://x/w\n',
                'curl -u "bot:" https://x/y && curl --user \'bot:\' https://x/z && curl -u"bot:" https://x/w',
            ),
            "open.sh": ('curl -u "bot:never closed https://x/y\n', 'curl -u "bot:'),
        }
        for name, (text, line) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, line]])

    def test_a_secret_in_code_is_blanked_by_the_default_whatever_holds_it(self):
        # Each line is picked by its address. A quoted value is sent only in a shape the service reads, so a secret
        # is blanked in a nested collection, a constructor, an interpolation or an argument list as anywhere else,
        # under a secret key or not; an environment variable's name, a key and an address are kept.
        cases = {
            "nested.py": (
                'connect("/db", credentials={"username": "admin", "value": "hunter2"}, opts=("ghp_abc123", {"v": "b"}))\n',
                'connect("/db", credentials={"username": "", "value": ""}, opts=("", {"v": ""}))',
            ),
            "headers.py": (
                'requests.get("/api/x", headers={"X-API-Key": ["k1", "k2"], "Accept": "json"})\n',
                'requests.get("/api/x", headers={"X-API-Key": ["", ""], "Accept": ""})',
            ),
            "Db.cs": (
                'Connect("/db", new { Password = new[] { "hunter2" }, Tokens = new List<string> { "t0k" },'
                ' ApiKey = Environment.GetEnvironmentVariable("API_KEY") });\n',
                'Connect("/db", new { Password = new[] { "" }, Tokens = new List<string> { "" },'
                ' ApiKey = Environment.GetEnvironmentVariable("API_KEY") });',
            ),
            "Db.java": (
                'connect("/db", Map.of("password", List.of("hunter2"),'
                ' "token", Arrays.asList("t0k", System.getenv("API_TOKEN"))));\n',
                'connect("/db", Map.of("", List.of(""), "", Arrays.asList("", System.getenv("API_TOKEN"))));',
            ),
            "Db.kt": (
                'connect("/db", mapOf("password" to listOf("hunter2"),'
                ' "token" to mutableListOf("t0k", System.getenv("API_TOKEN"))))\n',
                'connect("/db", mapOf("password" to listOf(""),'
                ' "token" to mutableListOf("", System.getenv("API_TOKEN"))))',
            ),
            "db.py": (
                'connect("/db", password=dict(value="hunter2"),'
                ' token=list(("t0k", getenv("API_TOKEN"))), secret=decode("k3y"))\n',
                'connect("/db", password=dict(value=""), token=list(("", getenv("API_TOKEN"))), secret=decode(""))',
            ),
            "tpl.ts": (
                'const s = `/db/${connect({password: "hunter2"})}/${user}`;\n',
                'const s = `/db/${connect({password: ""})}/${user}`;',
            ),
            "tpl.js": (
                'const s = `/db/${connect({url: `/a/${sign({key: "hunter2"})}`})}`;\n',
                'const s = `/db/${connect({url: `/a/${sign({key: ""})}`})}`;',
            ),
            "tpl.py": (
                "s = f\"/db/{connect(credentials={'value': 'hunter2'})}\"\n",
                "s = f\"/db/{connect(credentials={'value': ''})}\"",
            ),
            "Tpl.kt": ('val s = "/db/${connect(pin = "4711")}"\n', 'val s = "/db/${connect(pin = "")}"'),
            "Tpl.cs": (
                'var s = $"/db/{Connect(new { Auth = "Bearer abc" })}";\n',
                'var s = $"/db/{Connect(new { Auth = "" })}";',
            ),
            "run.py": (
                'subprocess.run(["mysql", "--password", "pw", "--token=t", "--host", "db.internal"])\n',
                'subprocess.run(["", "", "", "--token=", "", "db.internal"])',
            ),
            "curl.py": (
                'subprocess.run(["curl", "--user", "u:p", "-u", "bot:correct horse", "https://x/y"])\n',
                'subprocess.run(["", "", "", "", "", "https://x/y"])',
            ),
            "env.py": (
                'docker.run("/img", environment=["DB_PASSWORD=https://x/y", "HOST=db host", "PORT=8080"])\n',
                'docker.run("/img", environment=["DB_PASSWORD=", "HOST=", "PORT="])',
            ),
            "a.ts": (
                'fetch("/api/x", { secret: { v: "s" }, headers: { "X-API-Key": ["k"] }, mode: "cors" });\n',
                'fetch("/api/x", { secret: { v: "" }, headers: { "X-API-Key": [""] }, mode: "" });',
            ),
        }
        for name, (text, line) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, line]])

    def test_a_query_credential_in_an_interpolated_address_is_blanked_as_in_a_plain_one(self):
        # The address is judged with each interpolation a placeholder, so it is a URL either way.
        ts = "fetch(`https://api.example.com/${id}?api_key=hunter2`);\nfetch('https://api.example.com/x?api_key=hunter2');\n"
        py = 'get(f"https://api.example.com/{id}?api_key=hunter2")\nget("https://api.example.com/x?api_key=hunter2")\n'
        self.assertEqual(
            _lines("a.ts", ts),
            [[1, "fetch(`https://api.example.com/${id}?api_key=`);\nfetch('https://api.example.com/x?api_key=');"]],
        )
        self.assertEqual(
            _lines("a.py", py),
            [[1, 'get(f"https://api.example.com/{id}?api_key=")\nget("https://api.example.com/x?api_key=")']],
        )

    def test_a_number_under_a_secret_key_is_blanked_and_any_other_number_kept(self):
        self.assertEqual(
            _lines("a.py", 'connect("/db/main", password=123456, port=5432)\n'),
            [[1, 'connect("/db/main", password=, port=5432)']],
        )
        cs = 'class A { void F() { Connect("/db/main", new Conn { Password = 123456, Port = 5432 }); } }\n'
        self.assertEqual(
            _lines("A.cs", cs),
            [[1, 'class A { void F() { Connect("/db/main", new Conn { Password = , Port = 5432 }); } }']],
        )

    def test_a_nested_kotlin_block_comment_is_sent_as_its_markers(self):
        self.assertEqual(
            _lines("A.kt", 'fun f() { /* a /* b */ password: hunter2 */ get("/api/x") }\n'),
            [[1, 'fun f() { /*  /*  */   */ get("/api/x") }']],
        )

    def test_a_secret_in_a_string_a_number_an_interpolation_and_a_comment_is_blanked_in_every_language(self):
        cases = {
            "a.py": (
                'call("/api/x", token="hunter2", password=4711, key=f"k{n}hunter2", n=8)  # pw: hunter2\n',
                'call("/api/x", token="", password=, key=f"", n=8)  #  ',
            ),
            "a.ts": (
                'call("/api/x", {token: "hunter2", password: 4711, key: `k${n}hunter2`, n: 8}); /* pw /* hunter2 */\n',
                'call("/api/x", {token: "", password: , key: ``, n: 8}); /*  /*  */',
            ),
            "A.java": (
                'class A { void f() { call("/api/x", "hunter2", 8); int password = 4711; String key = STR."k\\{n}hunter2";'
                " /** pw: hunter2 */ } }\n",
                'class A { void f() { call("/api/x", "", 8); int password = ; String key = STR."\\{n}"; /**   */ } }',
            ),
            "A.kt": (
                'fun f() { call("/api/x", "hunter2", 8); val password = 4711L; val key = "k${n}hunter2";'
                " /* a /* b */ hunter2 */ }\n",
                'fun f() { call("/api/x", "", 8); val password = ; val key = ""; /*  /*  */  */ }',
            ),
            "A.cs": (
                'class A { void F() { Call("/api/x", "hunter2", 8); var password = 4711; var key = $"k{n}hunter2";'
                " /* pw: hunter2 */ } }\n",
                'class A { void F() { Call("/api/x", "", 8); var password = ; var key = $""; /*   */ } }',
            ),
        }
        for name, (text, sent) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, sent]])

    def test_code_keeps_only_the_shapes_the_service_reads(self):
        # Each line is picked by its address.
        cases = {
            "kept.py": (
                'get("https://api.acme.example/v1?key=abc", "kafka.internal:9092", "db:5432", "audit_raw.json",'
                ' "1.4.0", "io.acme:sdk:1.4", "./src", "GET /orders/{id}", True)\n',
                'get("https://api.acme.example/v1?key=", "kafka.internal:9092", "db:5432", "audit_raw.json",'
                ' "1.4.0", "io.acme:sdk:1.4", "./src", "GET /orders/{id}", True)',
            ),
            "urls.py": (
                'urlpatterns = [path("api/", include("orders.reports_urls")), path("x/", include("a_b.c_d"))]\n',
                'urlpatterns = [path("api/", include("orders.reports_urls")), path("x/", include("a_b.c_d"))]',
            ),
            "names.py": (
                'get("/x", headers={"X-Trace": t}, q=cfg["region"], u=os.environ.get("API_URL"))\n',
                'get("/x", headers={"X-Trace": t}, q=cfg["region"], u=os.environ.get("API_URL"))',
            ),
            "jwt.py": (
                'get("/x", t="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")\n',
                'get("/x", t="")',
            ),
            "tokens.py": (
                'get("/api/x", pin="4711", hex="9f8e7d6c5b4a39281706", plain="1234", v="v2", w="w")\n',
                'get("/api/x", pin="", hex="", plain="", v="", w="")',
            ),
            "modes.py": (
                'f = open("out/r.json", "w"); g = os.fdopen(fd, "rb"); h = Path("/x").open(mode="a+"); call("w")\n',
                'f = open("out/r.json", "w"); g = os.fdopen(fd, "rb"); h = Path("/x").open(mode="a+"); call("")',
            ),
            "modes.js": (
                'fs.openSync("/tmp/x", "a+"); fs.writeFileSync("/tmp/y", data, "utf8");\n',
                'fs.openSync("/tmp/x", "a+"); fs.writeFileSync("/tmp/y", data, "");',
            ),
            "Ctl.java": (
                '@KafkaListener(topics = "orders", groupId = "billing") void on(String m) { send("/x", "orders"); }\n',
                '@KafkaListener(topics = "orders", groupId = "billing") void on(String m) { send("/x", ""); }',
            ),
        }
        for name, (text, line) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, line]])

    def test_a_word_anywhere_inside_a_decorator_s_call_is_kept_and_nowhere_else(self):
        # Each line is picked by its decorator or address.
        cases = {
            "a.py": (
                '@router.get(route_for("status"), tags=[tag("orders")])\ndef status():\n    return call("word")\n',
                [[1, '@router.get(route_for("status"), tags=[tag("orders")])\ndef status():']],
            ),
            "a.ts": (
                "@Controller(prefix('orders'))\nexport class C {\n  @Get(join('a', 'b')) f() { return g('/x', 'w'); }\n}\n",
                [
                    [
                        1,
                        "@Controller(prefix('orders'))\nexport class C {\n  @Get(join('a', 'b')) f() { return g('/x', ''); }",
                    ]
                ],
            ),
            "A.java": (
                '@KafkaListener(topics = Topics.of("orders"))\nvoid on() { send("/x", wrap("orders")); }\n',
                [[1, '@KafkaListener(topics = Topics.of("orders"))\nvoid on() { send("/x", wrap("")); }']],
            ),
            "A.cs": (
                '[Route(Prefix("items"))]\npublic class C { void F() { Call("/x", Inner("w")); } }\n',
                [[1, '[Route(Prefix("items"))]\npublic class C { void F() { Call("/x", Inner("")); } }']],
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), expected)

    def test_a_comment_in_a_file_read_as_text_is_sent_as_its_marker_by_its_format_s_syntax(self):
        # `#` at a line's start or after white space and outside quotes in shell, steps and requirements; `//` and
        # `/* */` outside strings in Groovy and Kotlin script. A `#` in a URL or a quoted string is no comment.
        self.assertEqual(
            dependency_evidence.blank_secrets(
                "requirements.txt", "# Pins for acme==1.0\nrequests==2.31  # pinned\ngit+https://x/y#egg=z\n"
            ),
            "#   \nrequests==2.31  # \ngit+https://x/y#egg=z\n",
        )
        gradle = (
            "// top\nplugins { id 'java' } /* a\n b */\n"
            "repositories { maven { url \"https://x/y//z\" } } // tail\ndef s = 'a // b'\n"
        )
        self.assertEqual(
            dependency_evidence.blank_secrets("build.gradle.kts", gradle),
            "// \nplugins { id 'java' } /* \n  */\n"
            "repositories { maven { url \"https://x/y//z\" } } // \ndef s = 'a // b'\n",
        )
        self.assertEqual(
            _lines("Jenkinsfile", "pipeline { // c\n  stage('x') { sh 'curl https://a.example/x # q' } /* d */\n}\n"),
            [[2, "  stage('x') { sh 'curl https://a.example/x # q' } /*  */"]],
        )
        workflow = (
            "on: push\njobs:\n  a:\n    steps:\n      - run: curl https://a.example/#f # c2\n      - run: |\n"
            "          curl -fsS https://b.example/x  # c3\n          echo \"# no\" '#x' ${#v} https://c.example/z\n"
        )
        self.assertEqual(
            _lines(".github/workflows/ci.yml", workflow),
            [
                [5, "      - run: curl https://a.example/#f # "],
                [
                    7,
                    "          curl -fsS https://b.example/x  # \n          echo \"# no\" '#x' ${#v} https://c.example/z",
                ],
            ],
        )
        dockerfile = "RUN curl https://a.example/x \\\n  && pip install y  # why\n"
        self.assertEqual(
            _lines("Dockerfile", dockerfile), [[1, "RUN curl https://a.example/x \\\n  && pip install y  # "]]
        )

    def test_the_code_inside_an_interpolation_is_read_as_code(self):
        # Each line is picked by its address: the text around an interpolation is judged without it.
        cases = {
            "tpl.ts": ("const s = `/db/${host}/x`;\n", "const s = `/db/${host}/x`;"),
            "tpl.py": ('s = f"https://{host}/api?token={t}"\n', 's = f"https://{host}/api?token={t}"'),
            "Tpl.cs": ('Call("/api/x", $"Bearer {token} now");\n', 'Call("/api/x", $"{token}");'),
            "tpl.js": ('fetch("/api/x", `<b class="a">${x}</b>`);\n', 'fetch("/api/x", `${x}`);'),
        }
        for name, (text, line) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, line]])

    def test_a_secret_value_is_blanked_in_every_string_literal_form_with_its_quotes_kept(self):
        # Each line is picked by its address; each secret is a secret key's value in one of its language's forms.
        cases = {
            "a.py": [
                ('connect("/db/main", password= "hunter2")', 'connect("/db/main", password= "")'),
                ('connect("/db/main", password="""hunter2""")', 'connect("/db/main", password="""""")'),
                ("connect(\"/db/main\", password='''hunter2''')", "connect(\"/db/main\", password='''''')"),
                (
                    "connect(\"/db/main\", password=r'pw', token=b\"t\", api_key=f\"{x}k\", secret=rb'''s''')",
                    "connect(\"/db/main\", password=r'', token=b\"\", api_key=f\"\", secret=rb'''''')",
                ),
                (
                    'connect("/db/main", password=("a" "b"), token="a" + "b")',
                    'connect("/db/main", password=("" ""), token="" + "")',
                ),
                ('cfg = {"password": "pw", "url": "/db/main"}', 'cfg = {"password": "", "url": "/db/main"}'),
                ('api_key: str = "k"; get("/api/keys")', 'api_key: str = ""; get("/api/keys")'),
                ('os.environ["API_TOKEN"] = "t"; get("/api/keys")', 'os.environ["API_TOKEN"] = ""; get("/api/keys")'),
                (
                    'token = os.getenv("API_TOKEN", "dflt") or "other"; get("/api/keys")',
                    'token = os.getenv("API_TOKEN", "") or ""; get("/api/keys")',
                ),
                (
                    'get("/api/keys", token=os.environ["TOKEN"])  # password = "pw"',
                    'get("/api/keys", token=os.environ["TOKEN"])  #   ',
                ),
            ],
            "a.ts": [
                ("fetch('/db/main', {password: `hunter2`});", "fetch('/db/main', {password: ``});"),
                (
                    "fetch('/db/main', {token: `a${b}c`, \"api-key\": 'k', secret: \"s\"});",
                    "fetch('/db/main', {token: ``, \"api-key\": '', secret: \"\"});",
                ),
                (
                    "const apiKey: string = process.env.API_KEY ?? 'dflt'; fetch('/api/keys');",
                    "const apiKey: string = process.env.API_KEY ?? ''; fetch('/api/keys');",
                ),
                ("const token = 'k' + `j`; fetch('/api/keys');", "const token = '' + ``; fetch('/api/keys');"),
                ("headers['X-Api-Key'] = 'k'; fetch('/api/keys');", "headers['X-Api-Key'] = ''; fetch('/api/keys');"),
            ],
            "A.java": [
                ('String password = "pw"; var url = "/db/main";', 'String password = ""; var url = "/db/main";'),
                (
                    'var m = Map.of("password", "pw", "url", "/db/main");',
                    'var m = Map.of("", "", "", "/db/main");',
                ),
                (
                    '@Value("${db.password}") String p; var url = "/db/main";',
                    '@Value("${db.password}") String p; var url = "/db/main";',
                ),
            ],
            "A.kt": [
                ('val apiKey: String = "k$x"; val url = "/db/main"', 'val apiKey: String = ""; val url = "/db/main"'),
                (
                    'val m = mapOf("token" to """raw""", "url" to "/db/main")',
                    'val m = mapOf("token" to """""", "url" to "/db/main")',
                ),
                (
                    'val t = System.getenv("API_TOKEN") ?: "dflt"; get("/db/main")',
                    'val t = System.getenv("API_TOKEN") ?: ""; get("/db/main")',
                ),
            ],
            "A.cs": [
                (
                    'public string ApiKey { get; set; } = "k"; var url = "/db/main";',
                    'public string ApiKey { get; set; } = ""; var url = "/db/main";',
                ),
                (
                    'class A { public string Secret => @"s"; string url = "/db/main"; }',
                    'class A { public string Secret => @""; string url = "/db/main"; }',
                ),
                (
                    'Connect("/db/main", password: $"p{x}", token: $@"t", sig: """raw""");',
                    'Connect("/db/main", password: $"", token: $@"", sig: """""");',
                ),
                (
                    'var d = new Dictionary<string, string> { { "Password", "pw" }, { "Url", "/db/main" } };',
                    'var d = new Dictionary<string, string> { { "", "" }, { "", "/db/main" } };',
                ),
            ],
            "Dockerfile": [
                ("RUN curl --token abc https://x.io/y", "RUN curl --token  https://x.io/y"),
                ('RUN PASSWORD= "pw" curl https://x.io/y', 'RUN PASSWORD= "" curl https://x.io/y'),
            ],
            "Jenkinsfile": [
                (
                    "git url: 'https://x.io/r.git', password: \"\"\"pw\"\"\"; def token = '''t'''",
                    "git url: 'https://x.io/r.git', password: \"\"\"\"\"\"; def token = ''''''",
                ),
            ],
            ".github/workflows/ci.yml": [
                (
                    "- uses: acme/act@v1\n  with: {token: abc, repository: o/r}",
                    '- uses: acme/act@v1\n  with: {token: "", repository: o/r}',
                ),
            ],
        }
        for name, pairs in cases.items():
            for text, line in pairs:
                with self.subTest(name=name, text=text):
                    self.assertEqual(_lines(name, text + "\n"), [[1, line]])

    def test_a_secret_literal_across_lines_keeps_its_line_ends(self):
        cases = {
            "a.py": (
                'connect(\n  "/db/main",\n  password="""\nhunter2\n  """,\n  timeout=3,\n)\n',
                'connect(\n  "/db/main",\n  password="""\n\n""",',
            ),
            "a.ts": ("fetch('/db/main', {\n  token: `a\n  b`,\n});\n", "fetch('/db/main', {\n  token: `\n`,\n});"),
            "A.java": (
                'connect("/db/main",\n  password = """\n    pw\n    """);\n',
                'connect("/db/main",\n  password = """\n\n""");',
            ),
            "A.cs": ('Connect("/db/main",\n  token: @"a\nb");\n', 'Connect("/db/main",\n  token: @"\n");'),
        }
        for name, (text, item) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), [[1, item]])

    def test_names_reads_and_addresses_beside_a_secret_key_are_kept(self):
        # Only a literal is a value: a secret key's name, a read of one and a call's arguments are sent as they are.
        cases = {
            "a.py": 'token = os.getenv("API_TOKEN"); get("/api/keys")\nget("/api/a", token=read_token("/api/b"))\n',
            "a.ts": "const key = config['ApiKeys:Stripe']; fetch('/api/keys');\nfetch('/api/token', '/api/b');\n",
            "A.cs": 'var token = Configuration["Jwt:SigningKey"]; var url = "/api/keys";\n',
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertEqual("\n".join(item for _, item in _lines(name, text)), text.rstrip("\n"))

    def test_environment_and_configuration_reads_by_token_never_in_comments_or_strings(self):
        cases = {
            "a.py": (
                'a = os.environ["A"]\n# os.getenv("NO")\ns = "getenv"\nb = os.getenv("B")\nc = getenv("C")\nd = x.environ\n',
                [[1, 'a = os.environ["A"]'], [4, 'b = os.getenv("B")\nc = getenv("C")']],
            ),
            "a.ts": (
                "const a = process.env.A;\n// process.env.NO\nconst b = import.meta.env.VITE_B;\nconst c = 'env';\n",
                [[1, "const a = process.env.A;"], [3, "const b = import.meta.env.VITE_B;"]],
            ),
            "A.java": (
                'String a = System.getenv("A");\n/* System.getenv("NO") */\nString b = getenv;\n',
                [[1, 'String a = System.getenv("A");'], [3, "String b = getenv;"]],
            ),
            "A.kt": ('val a = System.getenv("A")\nval b = "getenv"\n', [[1, 'val a = System.getenv("A")']]),
            "A.cs": (
                'var a = Environment.GetEnvironmentVariable("A");\nvar b = builder.Configuration["Orders:Url"];\n'
                'var c = config.GetValue<string>("C");\nvar d = config.GetSection("D");\nvar e = GetConnectionString("E");\n'
                'var f = config.GetSection;\n// Configuration["NO"]\n',
                [
                    [
                        1,
                        'var a = Environment.GetEnvironmentVariable("A");\nvar b = builder.Configuration["Orders:Url"];\n'
                        'var c = config.GetValue<string>("C");\nvar d = config.GetSection("D");\nvar e = GetConnectionString("E");',
                    ]
                ],
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(_lines(name, text), expected)

    def test_route_handler_exports_in_ts_and_js_only(self):
        text = (
            "export async function GET(req) {}\nexport function POST() {}\nexport const PUT = handler;\n"
            "export { handler as PATCH, other as get, DELETE };\nfunction OPTIONS() {}\nconst HEAD = 1;\n"
            "import { GET as G } from 'x';\nexport { HEAD } from 'h';\n"
        )
        expected = [
            [
                1,
                "export async function GET(req) {}\nexport function POST() {}\nexport const PUT = handler;\n"
                "export { handler as PATCH, other as get, DELETE };",
            ],
            [8, "export { HEAD } from 'h';"],
        ]
        self.assertEqual(_lines("app/api/orders/route.ts", text), expected)
        self.assertEqual(_lines("route.mjs", "export const GET = 1;\n"), [[1, "export const GET = 1;"]])
        self.assertEqual(_lines("A.java", "class A { public void GET() {} }\n"), [])

    def test_route_handlers_exported_from_a_destructured_binding(self):
        # Next.js with Auth.js: the handlers are a destructured binding of what an import gives.
        text = "import { handlers } from '@/auth';\n\n\n\n\n\n\nexport const { GET, POST } = handlers;\n"
        self.assertEqual(
            _lines("app/api/auth/[...nextauth]/route.ts", text),
            [[1, "import { handlers } from '@/auth';"], [8, "export const { GET, POST } = handlers;"]],
        )
        self.assertEqual(_lines("route.ts", "const { GET } = handlers;\n"), [])

    def test_a_pick_runs_from_its_innermost_bracket_until_its_brackets_close_and_holds_at_most_five_lines(self):
        text = "r = httpx.post(\n    url,\n    '/api/orders',\n    json=body,\n)\n"
        self.assertEqual(
            _lines("a.py", text), [[1, "r = httpx.post(\n    url,\n    '/api/orders',\n    json=body,\n)"]]
        )
        text = "fetch('/api/orders', {\n  method: 'POST',\n  body,\n});\n"
        self.assertEqual(
            _lines("a.ts", text), [[1, "fetch('/api/orders', {\n  method: 'POST',\n  body,\n});"]], "forward"
        )
        text = "export function url(id: string): string {\n  return `/api/carts/${id}`;\n}\n"
        self.assertEqual(_lines("a.ts", text), [[2, "  return `/api/carts/${id}`;"]], "a brace is no bracket")
        text = "def f():\n    return {\n        'a': '/api/x',\n    }\n"
        self.assertEqual(
            _lines("a.py", text), [[3, "        'a': '/api/x',"]], "a brace is no bracket in Python either"
        )
        text = "call(\n" + "  a,\n" * 6 + "  '/api/far',\n)\n"
        self.assertEqual(_lines("a.py", text), [[4, "  a,\n  a,\n  a,\n  a,\n  '/api/far',"]])
        text = "fetch(\n  a,\n  `${base}/api`,\n  { method: 'POST' })\n"
        self.assertEqual(_lines("a.ts", text), [[1, "fetch(\n  a,\n  `${base}/api`,\n  { method: 'POST' })"]])
        text = "const x = f({\n  b: [\n    '/api/x',\n  ],\n});\n"
        self.assertEqual(_lines("a.ts", text), [[2, "  b: [\n    '/api/x',\n  ],"]], "the innermost bracket")
        text = "a = '/api/one'\nb = 1\nc = '/api/two'\n\nd = 2\ne = '/api/three'\n"
        self.assertEqual(_lines("a.py", text), [[1, "a = '/api/one'"], [3, "c = '/api/two'"], [6, "e = '/api/three'"]])
        text = "a = '/api/one'\r\nb = '/api/two'\rc = 3\n"
        self.assertEqual(_lines("a.py", text), [[1, "a = '/api/one'\r\nb = '/api/two'"]], "their own line ends")

    def test_step_file_lines_with_an_address_or_a_step_word_and_their_continuations(self):
        workflow = (
            "on: push\njobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n        with:\n"
            "          repository: acme/tools\n      - run: |\n          curl -sSL \\\n            -o y \\\n"
            "            -L \\\n            -f \\\n            -s \\\n            https://example.com/x\n"
            "          github-script and gitlab\n          docker build -t a .\n"
        )
        self.assertEqual(
            _lines(".github/workflows/ci.yml", workflow),
            [
                [5, "      - uses: actions/checkout@v4"],
                [7, "          repository: acme/tools"],
                [
                    9,
                    "          curl -sSL \\\n            -o y \\\n            -L \\\n            -f \\\n            -s \\\n            https://example.com/x",
                ],
                [16, "          docker build -t a ."],
            ],
        )
        self.assertEqual(
            _lines("Dockerfile", "FROM python\nRUN git clone https://x/y\n"), [[2, "RUN git clone https://x/y"]]
        )
        script = "#!/bin/sh\n# Pushes the image.\ndocker push a/b # the image\necho a#image\n"
        self.assertEqual(
            _lines("release.sh", script),
            [[3, "docker push a/b #  \necho a#image"]],
            "nothing in a comment, and a comment is sent as its marker",
        )
        self.assertEqual(
            _lines(".github/workflows/r.yml", "on:\n  workflow_call:\n"),
            [[2, "  workflow_call:"]],
            "a reusable workflow",
        )

    def test_code_its_grammar_cannot_read_sends_nothing_and_is_left_out(self):
        # A string its line never closes, and a decorator the file ends with, are an error covering a value: there
        # the grammar cannot tell code from text.
        files = {
            "broken.py": 'import a\nx = """\n/api/never closed\n',
            "Dangling.java": 'class A {}\n@Path("/x")\n',
            "ok.py": "u = '/api/x'\n",
        }
        evidence = dependency_evidence.collect(_checkout(files, Path(self._tmp())))
        self.assertEqual(evidence["statements"], {})
        self.assertEqual(evidence["lines"], {"ok.py": [[1, "u = '/api/x'"]]})
        self.assertCountEqual(evidence["left_out"], ["broken.py", "Dangling.java"])
        with mock.patch.object(dependency_evidence, "_parser", side_effect=ImportError("no grammars")):
            evidence = dependency_evidence.collect(_checkout({"ok.py": "import a\nu = '/api/x'\n"}, Path(self._tmp())))
        self.assertEqual((evidence["statements"], evidence["lines"], evidence["left_out"]), ({}, {}, ["ok.py"]))
        # Kotlin's grammar comes from the release's loader: where it cannot be had, the loader raises.
        dependency_evidence._parser.cache_clear()
        self.addCleanup(dependency_evidence._parser.cache_clear)
        with mock.patch("infra.tool_registry.kotlin_language", side_effect=RuntimeError("no Kotlin grammar")):
            evidence = dependency_evidence.collect(
                _checkout({"A.kt": 'import a.B\nval u = "/api/x"\n'}, Path(self._tmp()))
            )
        self.assertEqual((evidence["statements"], evidence["lines"], evidence["left_out"]), ({}, {}, ["A.kt"]))

    def _tmp(self) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return str(Path(tmp.name) / "repo")

    def test_lines_come_from_code_and_step_files_only_and_not_from_tests(self):
        files = {"a.py": "u = '/api/x'\n", "tests/test_a.py": "u = '/api/x'\n", "README.md": "see /api/x\n"}
        files |= {"a.min.js": "u='/api/x'", "a.d.ts": "declare const u = '/api/x';\n", "run.sh": "curl https://x\n"}
        files |= {"setup.py": "url = 'https://x/y'\n"}
        evidence = dependency_evidence.collect(_checkout(files, Path(self._tmp())))
        self.assertEqual(evidence["lines"], {"a.py": [[1, "u = '/api/x'"]], "run.sh": [[1, "curl https://x"]]})
        self.assertEqual(evidence["statements"], {})


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"

    def test_configuration_files_by_name_at_any_depth_whole_and_never_a_dotenv(self):
        configs = ["docker-compose.yml", "deploy/docker-compose.prod.yaml", "compose.yaml", "svc/compose.override.yml"]
        configs += [
            ".env.example",
            "api/.env.example",
            "src/Api/appsettings.json",
            "src/Api/appsettings.Development.json",
        ]
        configs += ["app/src/main/resources/application.yml", "application-dev.yaml", "application.properties"]
        configs += ["bootstrap.yml", "boot/bootstrap-cloud.yaml", ".gitmodules", "docs/CNAME"]
        others = [".env", ".env.local", "api/.env.production", ".env.sample", "tests/compose.yaml", "e2e/.env.example"]
        others += ["cname", "settings.yml", "app.config.json", "fixtures/appsettings.json"]
        files = {name: "a: 1\n" for name in configs + others}
        evidence = dependency_evidence.collect(_checkout(files, self.root))
        self.assertEqual(evidence["paths"], sorted(configs + others))
        self.assertEqual(evidence["manifests"], {name: "a: 1\n" for name in configs})
        self.assertEqual((evidence["left_out"], evidence["lines"]), ([], {}))

    def test_kubernetes_manifests_and_helm_charts_by_what_they_hold_and_where(self):
        files = {
            "k8s/deploy.yaml": "apiVersion: apps/v1\nkind: Deployment\n",
            "charts/web/templates/svc.yml": "{{- if .Values.on }}\napiVersion: v1\r\nkind: Service\n{{- end }}\n",
            "k8s/list.yaml": "items:\n  - apiVersion: v1\n    kind: Service\n",
            "k8s/only-kind.yaml": "kind: Service\n",
            "charts/web/Chart.yaml": "apiVersion: v2\nname: web\n",
            "charts/web/values.yaml": "image: web\n",
            "charts/web/values-prod.yaml": "image: web\n",
            "charts/web/values.yml": "image: web\n",
            "other/values.yaml": "image: x\n",
            ".github/workflows/deploy.yml": "apiVersion: v1\nkind: Pod\n",
            "tests/k8s.yaml": "apiVersion: v1\nkind: Pod\n",
        }
        evidence = dependency_evidence.collect(_checkout(files, self.root))
        sent = [
            "k8s/deploy.yaml",
            "charts/web/templates/svc.yml",
            "charts/web/values.yaml",
            "charts/web/values-prod.yaml",
        ]
        self.assertEqual(evidence["manifests"], {name: files[name] for name in sent})
        self.assertNotIn(".github/workflows/deploy.yml", evidence["manifests"], "a workflow is a step file")
        self.assertEqual(evidence["paths"], sorted(files))

    def test_a_configuration_file_over_the_limit_is_left_out_and_secrets_are_blanked(self):
        compose = "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: hunter2\n"
        files = {"compose.yaml": compose, "appsettings.json": '{"ApiKey": "k"}'}
        files["big.yaml"] = "apiVersion: v1\nkind: Pod\n" + "#" * len(compose)
        root = _checkout(files, self.root)
        with mock.patch.object(dependency_evidence, "MAX_MANIFEST_BYTES", len(compose)):
            evidence = dependency_evidence.collect(root)
        blanked = {"compose.yaml": compose.replace("hunter2", '""'), "appsettings.json": '{"ApiKey": ""}'}
        self.assertEqual(evidence["manifests"], blanked)
        self.assertEqual(evidence["left_out"], ["big.yaml"], "a YAML file too large to read is left out")
        with mock.patch.object(dependency_evidence, "MAX_MANIFEST_BYTES", 10):
            evidence = dependency_evidence.collect(root)
        left_out = ["appsettings.json", "big.yaml", "compose.yaml"]
        self.assertEqual((evidence["manifests"], evidence["left_out"]), ({}, left_out))

    def test_json_schemas_are_sent_at_any_depth_but_not_from_tests(self):
        schema = '{\n  "$id": "https://acme.dev/health_report.schema.json",\n  "properties": {"token": {"type": "string"}}\n}\n'
        files = {"schemas/health_report.schema.json": schema, "order.schema.json": '{"$id": "order"}'}
        files |= {"tests/fixtures/x.schema.json": "{}", "src/x_test/a.schema.json": "{}", "schema.json": "{}"}
        files |= {"health_report.json": "{}", "a.schema.yaml": "$id: a\n"}
        evidence = dependency_evidence.collect(_checkout(files, self.root))
        self.assertEqual(
            evidence["manifests"],
            {
                "schemas/health_report.schema.json": schema,
                "order.schema.json": '{"$id": "order"}',
                "src/x_test/a.schema.json": "{}",
            },
            "a schema with no data is sent as it is, a property named like a secret too",
        )
        self.assertEqual(evidence["paths"], sorted(files))

    def test_a_manifest_sends_its_packages_as_they_are_and_blanks_its_secrets(self):
        # A package, version or alias named like a secret (jsonwebtoken, a credentials provider, a secrets manager)
        # names a package and stays; a setting's secret, a URL's userinfo and nothing else is blanked.
        files = {
            "package.json": (
                '{"name": "web", "dependencies": {"jsonwebtoken": "^9.0.0", "@aws-sdk/credential-providers": "^3.0.0",'
                ' "tools": "git+https://bot:ghp_x@github.com/acme/tools.git"}, "config": {"apiKey": "k"}}\n'
            ),
            "package-lock.json": (
                '{"packages": {"node_modules/jsonwebtoken": {"version": "9.0.0",'
                ' "resolved": "https://u:p@npm.acme.dev/jsonwebtoken-9.0.0.tgz"}}}\n'
            ),
            "pyproject.toml": (
                '[project]\nname = "api"\ndependencies = ["tokenizers>=0.15"]\n'
                '[tool.poetry.dependencies]\nsecretstorage = "^3.3"\n[tool.publish]\npassword = "s3cret"\n'
            ),
            "setup.cfg": (
                "[options]\ninstall_requires =\n    keyring\n[options.extras_require]\nsecrets = keyring\n"
                "[upload]\npassword = s3cret\n"
            ),
            "gradle.properties": "signing.password=s3cret\njjwtVersion=0.11.5\nawsSecretsManagerVersion=2.0\n",
            "gradle/libs.versions.toml": (
                '[versions]\njjwt-token = "0.11.5"\n'
                '[libraries]\nsecrets-manager = { module = "com.amazonaws:aws-secretsmanager", version = "1.0" }\n'
            ),
            "pom.xml": (
                "<project><properties><gpg.passphrase>pp</gpg.passphrase><aws-secretsmanager.version>2.0"
                "</aws-secretsmanager.version>"
                "</properties></project>\n"
            ),
            "requirements.txt": "--extra-index-url https://user:pw@pypi.acme.dev/simple\ntokenizers==0.15\n",
            "tsconfig.json": '{"compilerOptions": {"paths": {"@auth/token/*": ["src/token/*"]}}}\n',
        }
        evidence = dependency_evidence.collect(_checkout(files, self.root))
        blanked = {
            "package.json": files["package.json"].replace("bot:ghp_x@", "").replace('"k"', '""'),
            "package-lock.json": files["package-lock.json"].replace("u:p@", ""),
            "pyproject.toml": files["pyproject.toml"].replace('"s3cret"', '""'),
            "setup.cfg": files["setup.cfg"].replace("s3cret", '""'),
            "gradle.properties": files["gradle.properties"].replace("s3cret", '""'),
            "pom.xml": files["pom.xml"].replace(">pp<", "><"),
            "requirements.txt": files["requirements.txt"].replace("user:pw@", ""),
        }
        kept = {name: files[name] for name in ("gradle/libs.versions.toml", "tsconfig.json")}
        self.assertEqual(evidence["manifests"], {**kept, **blanked})


class BlankSecretsTests(unittest.TestCase):
    def assertBlanked(self, name: str, text: str, expected: str):
        blanked = dependency_evidence.blank_secrets(name, text)
        self.assertEqual(blanked, expected)
        self.assertEqual(len(dependency_evidence._lines(blanked)), len(dependency_evidence._lines(text)))

    def test_yaml_values_lists_blocks_and_urls(self):
        text = (
            "services:\n"
            "  db:\n"
            "    image: postgres:16\n"
            "    environment:\n"
            "      POSTGRES_PASSWORD: hunter2  # dev only\n"
            "      - DB_TOKEN=abc\n"
            '      - "API_KEY=abc"\n'
            "      DATABASE_URL: postgres://user:pa55@db:5432/app?sslmode=off&password=x\n"
            "      ORDERS_API_URL: http://orders-api:8000\n"
            "    secrets:\n"
            "      - db_password\n"
            "    Private_Key: |\n"
            "      -----BEGIN KEY-----\n"
            "      abc: def\n"
            "\n"
            "    credentials:\n"
            "      user: admin\n"
            "      nested:\n"
            "        - 'x'\n"
            "      cert: >-\n"
            "        line\n"
            "    tokenizer: 'kept?'\n"
            "    ports: ['5432:5432']\n"
        )
        expected = (
            "services:\n"
            "  db:\n"
            "    image: postgres:16\n"
            "    environment:\n"
            '      POSTGRES_PASSWORD: ""  #  \n'
            "      - DB_TOKEN=\n"
            '      - "API_KEY="\n'
            "      DATABASE_URL: postgres://db:5432/app?sslmode=off&password=\n"
            "      ORDERS_API_URL: http://orders-api:8000\n"
            "    secrets:\n"
            '      - ""\n'
            "    Private_Key: |\n"
            '      ""\n'
            '      ""\n'
            "\n"
            "    credentials:\n"
            '      user: ""\n'
            "      nested:\n"
            '        - ""\n'
            "      cert: >-\n"
            '        ""\n'
            '    tokenizer: ""\n'
            "    ports: ['5432:5432']\n"
        )
        self.assertBlanked("docker-compose.yml", text, expected)

    def test_json_values_objects_arrays_comments_and_connection_strings(self):
        text = (
            "{\n"
            '  // "Password": "comment"\n'
            '  "ConnectionStrings": {\n'
            '    "Default": "Server=db;User Id=sa;Password=Secret1;Encrypt=no",\n'
            '    "Redis": "redis://:pw@cache:6379"\n'
            "  },\n"
            '  "Jwt": { "SigningSecret": "abc", "Issuer": "https://auth.example.com" },\n'
            '  "ApiKeys": {\n    "Stripe": "sk_live",\n    "List": ["a", 1, {"x": "y"}]\n  },\n'
            '  "AccessToken": 12345,\n'
            '  "Orders": { "BaseUrl": "http://orders-api" }\n'
            "}\n"
        )
        expected = (
            "{\n"
            "  //  \n"
            '  "ConnectionStrings": {\n'
            '    "Default": "Server=db;User Id=sa;Password=;Encrypt=no",\n'
            '    "Redis": "redis://cache:6379"\n'
            "  },\n"
            '  "Jwt": { "SigningSecret": "", "Issuer": "https://auth.example.com" },\n'
            '  "ApiKeys": {\n    "Stripe": "",\n    "List": ["", "", {"x": ""}]\n  },\n'
            '  "AccessToken": "",\n'
            '  "Orders": { "BaseUrl": "http://orders-api" }\n'
            "}\n"
        )
        self.assertBlanked("appsettings.Production.json", text, expected)
        json.loads(re.sub(r"(?m)^ *//.*$", "", dependency_evidence.blank_secrets("appsettings.json", text)))

    def test_env_example_properties_and_gitmodules(self):
        self.assertBlanked(
            ".env.example",
            'SECRET_KEY=changeme\nexport GITHUB_TOKEN="ghp_x"\nORDERS_API_URL=http://orders:8000\n# API_KEY=abc\n',
            'SECRET_KEY=""\nexport GITHUB_TOKEN=""\nORDERS_API_URL=http://orders:8000\n# \n',
        )
        self.assertBlanked(
            "application.properties",
            "spring.datasource.url=jdbc:postgresql://u:p@db/app\r\nspring.datasource.password = s3cret\r\nserver.port=8080\r\n",
            'spring.datasource.url=jdbc:postgresql://db/app\r\nspring.datasource.password = ""\r\nserver.port=8080\r\n',
        )
        self.assertBlanked(
            ".gitmodules",
            '[submodule "tools"]\n\tpath = tools\n\turl = https://bot:ghp_x@github.com/acme/tools.git\n',
            '[submodule "tools"]\n\tpath = tools\n\turl = https://github.com/acme/tools.git\n',
        )
        self.assertBlanked("CNAME", "docs.acme.dev\n", "docs.acme.dev\n")

    def test_yaml_flow_collections_under_a_secret_key_or_holding_one(self):
        text = (
            "services:\n"
            "  db:\n"
            "    environment: {POSTGRES_PASSWORD: hunter2, POSTGRES_USER: app}\n"
            "    env: [DB_TOKEN=abc, \"API_KEY=def\", 'PLAIN=ok']\n"
            "    secrets: [a, {b: c}]\n"
            "    nested: {creds: {password: x, user: y}, list: [1, {token: z}]}\n"
            "    across: {\n"
            "      password: hunter2,  # token: t\n"
            '      "api_key": "k",\n'
            "      host: db.internal,\n"
            "    }\n"
            "    ports: ['5432:5432']\n"
        )
        expected = (
            "services:\n"
            "  db:\n"
            '    environment: {POSTGRES_PASSWORD: "", POSTGRES_USER: app}\n'
            "    env: [DB_TOKEN=, \"API_KEY=\", 'PLAIN=ok']\n"
            '    secrets: ["", {b: ""}]\n'
            '    nested: {creds: {password: "", user: y}, list: [1, {token: ""}]}\n'
            "    across: {\n"
            '      password: "",  #  \n'
            '      "api_key": "",\n'
            "      host: db.internal,\n"
            "    }\n"
            "    ports: ['5432:5432']\n"
        )
        self.assertBlanked("compose.yaml", text, expected)

    def test_yaml_anchors_tags_aliases_multi_line_scalars_and_compact_lists(self):
        text = (
            "password: &pw !!str hunter2\n"
            "other: *pw\n"
            'api_key: "quoted\n'
            '  across"  # c\n'
            "token: plain\n"
            "  continued\n"
            "tokens:\n"
            "- one\n"
            "- two\n"
            "after: kept\n"
            "credentials:\n"
            "  - user: u\n"
            "    pass: p\n"
            "  - |\n"
            "    block\n"
            "helm: {{ .Values.host }}\n"
            "secret: {{ .Values.secret | quote }}\n"
        )
        expected = (
            'password: &pw !!str ""\n'
            "other: *pw\n"
            'api_key: ""\n'
            "  # \n"
            'token: ""\n'
            '  ""\n'
            "tokens:\n"
            '- ""\n'
            '- ""\n'
            "after: kept\n"
            "credentials:\n"
            '  - user: ""\n'
            '    pass: ""\n'
            "  - |\n"
            '    ""\n'
            "helm: {{ .Values.host }}\n"
            'secret: {{ "" }}\n'
        )
        self.assertBlanked("values.yaml", text, expected)

    def test_a_yaml_mapping_named_for_a_secret_blanks_its_value_in_either_order_and_form(self):
        text = (
            "env:\n"
            "  - {name: DB_PASSWORD, value: a}\n"
            "  - {value: b, name: API_TOKEN}\n"
            "  - value: c\n"
            "    name: STRIPE_KEY\n"
            "  - value: d\n"
            "    name: ORDERS_URL\n"
        )
        expected = (
            "env:\n"
            '  - {name: DB_PASSWORD, value: ""}\n'
            '  - {value: "", name: API_TOKEN}\n'
            '  - value: ""\n'
            "    name: STRIPE_KEY\n"
            "  - value: d\n"
            "    name: ORDERS_URL\n"
        )
        self.assertBlanked("k8s/deploy.yaml", text, expected)

    def test_settings_separators_quotes_and_continued_lines(self):
        self.assertBlanked(
            "application.properties",
            "a.password secret1\nb.token=one \\\n  two\nc.url=http://u:p@h/x\n! d.password=x\n",
            'a.password ""\nb.token=""\n\nc.url=http://h/x\n! \n',
        )
        self.assertBlanked(
            ".env.example",
            "PASSWORD=\"multi\nline\" # c\nTOKEN='single'\nAPI_KEY = spaced # c\nURL=http://x # c\n",
            'PASSWORD=""\n # \nTOKEN=""\nAPI_KEY = "" # \nURL=http://x # \n',
        )

    def test_text_blanks_every_quoting_and_white_space_around_its_separator(self):
        # A shell script or a Dockerfile is text: every quoting, and the white space around `=` and `:`.
        text = (
            'PASSWORD= "a b"\n'
            "TOKEN = 'c'\n"
            "api_key: `d`\n"
            'secret = """e\nf"""\n'
            "sig='''g'''\n"
            'json=\'{"password": "h", "token":"i"}\'\n'
            "pwd: j\n"
            "pass:k\n"
            "mysql --password l -u root\n"
        )
        expected = (
            'PASSWORD= ""\n'
            "TOKEN = ''\n"
            "api_key: ``\n"
            'secret = """\n"""\n'
            "sig=''''''\n"
            'json=\'{"password": "", "token":""}\'\n'
            "pwd: \n"
            "pass:k\n"
            "mysql --password  -u root\n"
        )
        self.assertEqual(dependency_evidence.blank_secrets("CNAME", text), expected)

    def test_a_json_schema_is_blanked_in_all_the_data_it_holds_and_only_there(self):
        text = (
            '{"$id": "https://acme.dev/settings.schema.json", "required": ["password"],\n'
            ' "properties": {\n'
            '  "password": {"type": "string", "default": "hunter2", "examples": ["a", "b"], "minLength": 8},\n'
            '  "token": {"anyOf": [{"const": "x"}, {"enum": ["y", 1]}], "description": "The API token"},\n'
            '  "db": {"default": {"host": "h", "port": 5432}, "properties": {"url": {"default": "postgres://u:p@db"}}},\n'
            '  "secret": {"$ref": "#/$defs/value"}, "api_token": {"allOf": [{"$ref": "#/definitions/s"}]},\n'
            '  "default": {"type": "boolean"}, "status": {"enum": ["ok", "down"]}\n'
            " },\n"
            ' "$defs": {"value": {"type": "string", "default": "hunter2"}},\n'
            ' "definitions": {"s": {"examples": ["hunter2"], "example": true}}}\n'
        )
        expected = (
            '{"$id": "https://acme.dev/settings.schema.json", "required": ["password"],\n'
            ' "properties": {\n'
            '  "password": {"type": "string", "default": "", "examples": ["", ""], "minLength": 8},\n'
            '  "token": {"anyOf": [{"const": ""}, {"enum": ["", ""]}], "description": "The API token"},\n'
            '  "db": {"default": {"host": "", "port": ""}, "properties": {"url": {"default": ""}}},\n'
            '  "secret": {"$ref": "#/$defs/value"}, "api_token": {"allOf": [{"$ref": "#/definitions/s"}]},\n'
            '  "default": {"type": "boolean"}, "status": {"enum": ["", ""]}\n'
            " },\n"
            ' "$defs": {"value": {"type": "string", "default": ""}},\n'
            ' "definitions": {"s": {"examples": [""], "example": ""}}}\n'
        )
        self.assertBlanked("schemas/settings.schema.json", text, expected)

    def test_toml_tables_dotted_keys_inline_tables_arrays_and_every_string_form(self):
        text = (
            "[tool.publish]\n"
            'password = """multi\nline"""\n'
            "token = 'literal'\n"
            "api.key = 123  # token=abc\n"
            'auth = { user = "u", pwd = "p", nested = [1, { a = "b" }] }\n'
            'url = "https://u:p@pypi.acme.dev/simple"\n'
            "[tool.secrets]\n"
            'kept = ["a",\n  # password=c\n  "b"]\n'
            "[[tool.poetry.source]]\n"
            'name = "acme"\n'
        )
        expected = (
            "[tool.publish]\n"
            'password = ""\n\n'
            'token = ""\n'
            'api.key = ""  # \n'
            'auth = { user = "u", pwd = "", nested = [1, { a = "b" }] }\n'
            'url = "https://pypi.acme.dev/simple"\n'
            "[tool.secrets]\n"
            'kept = ["",\n  # \n  ""]\n'
            "[[tool.poetry.source]]\n"
            'name = "acme"\n'
        )
        self.assertBlanked("pyproject.toml", text, expected)
        tomllib.loads(dependency_evidence.blank_secrets("pyproject.toml", text))

    def test_ini_sections_and_values_continued_on_deeper_lines(self):
        text = (
            "[metadata]\nname = api\n"
            "[options]\ninstall_requires =\n    tokenizers==0.15\n    pyjwt\n"
            "[options.extras_require]\nsecrets = keyring\n"
            "[upload]\npassword = s3cret\n  more\nrepository: https://u:p@upload.pypi.org\n; token=abc\n"
        )
        expected = (
            "[metadata]\nname = api\n"
            "[options]\ninstall_requires =\n    tokenizers==0.15\n    pyjwt\n"
            "[options.extras_require]\nsecrets = keyring\n"
            '[upload]\npassword = ""\n\nrepository: https://upload.pypi.org\n; \n'
        )
        self.assertBlanked("setup.cfg", text, expected)
        self.assertBlanked(
            ".gitmodules", '[submodule "token"]\n\tpath = token\n', '[submodule "token"]\n\tpath = token\n'
        )

    def test_xml_elements_attributes_cdata_and_comments(self):
        text = (
            "<?xml version='1.0'?>\n"
            "<project><!-- password=c -->\n"
            "  <properties><gpg.passphrase>pp</gpg.passphrase><jjwt.version>0.11</jjwt.version></properties>\n"
            '  <credentials>\n    <user>u</user>\n    <pw a="1">p</pw>\n  </credentials>\n'
            '  <server password="x" id="y"/><url>https://u:p@h/x</url>\n'
            "  <x><![CDATA[token=abc]]></x><ApiKey><![CDATA[k]]></ApiKey>\n"
            '  <PackageReference Include="System.IdentityModel.Tokens.Jwt" Version="7.0.0" />\n'
            "</project>\n"
        )
        expected = (
            "<?xml version='1.0'?>\n"
            "<project><!--  -->\n"
            "  <properties><gpg.passphrase></gpg.passphrase><jjwt.version>0.11</jjwt.version></properties>\n"
            '  <credentials>\n    <user></user>\n    <pw a=""></pw>\n  </credentials>\n'
            '  <server password="" id="y"/><url>https://h/x</url>\n'
            "  <x><![CDATA[token=]]></x><ApiKey><![CDATA[]]></ApiKey>\n"
            '  <PackageReference Include="System.IdentityModel.Tokens.Jwt" Version="7.0.0" />\n'
            "</project>\n"
        )
        self.assertBlanked("Api.csproj", text, expected)

    def test_an_authorization_value_is_blanked_whatever_its_scheme(self):
        self.assertBlanked(
            "application.yml",
            "a: 'Authorization: Basic dXNlcg=='\nb: -H \"Authorization: token ghp_x\"\nc: Bearer eyJ.abc\n"
            "headers:\n  Authorization: Digest x\n  Proxy-Authorization: Basic y\n",
            "a: 'Authorization: '\nb: -H \"Authorization: \"\nc: Bearer \n"
            'headers:\n  Authorization: ""\n  Proxy-Authorization: ""\n',
        )
        self.assertBlanked(
            "appsettings.json", '{"Headers": {"Authorization": "Basic x"}}', '{"Headers": {"Authorization": ""}}'
        )

    def test_a_dockerfile_blanks_env_arg_and_label_values_in_either_form(self):
        text = (
            "# syntax=docker/dockerfile:1\n"
            "FROM python:3.12\n"
            "ARG DB_PASSWORD=s3cret\n"
            'ARG API_TOKEN="a b"\n'
            "ENV PASSWORD hunter2 and more\n"
            "ENV SMTP_PASS=x TOKEN='y z' \\\n"
            "    ORDERS_URL=https://u:p@orders\n"
            "ENV ORDERS_URL http://orders\n"
            "LABEL org.opencontainers.image.source=https://github.com/acme/api secret=x\n"
            'RUN curl -H "Authorization: Basic dXNlcg==" https://acme.dev\n'
            "RUN <<EOF\npassword=x\nENV TOKEN kept\nEOF\n"
        )
        expected = (
            "# \n"
            "FROM python:3.12\n"
            "ARG DB_PASSWORD=\n"
            'ARG API_TOKEN=""\n'
            "ENV PASSWORD \n"
            "ENV SMTP_PASS= TOKEN='' \\\n"
            "    ORDERS_URL=https://orders\n"
            "ENV ORDERS_URL http://orders\n"
            "LABEL org.opencontainers.image.source=https://github.com/acme/api secret=\n"
            'RUN curl -H "Authorization: " https://acme.dev\n'
            "RUN <<EOF\npassword=\nENV TOKEN kept\nEOF\n"
        )
        edits = dependency_evidence._merged(dependency_evidence._dockerfile_edits(text))
        self.assertEqual(dependency_evidence._blanked(text, edits), expected)
        escaped = "# escape=`\nENV TOKEN a` b `\n  c\nENV PASSWORD=x` y\n"
        edits = dependency_evidence._merged(dependency_evidence._dockerfile_edits(escaped))
        self.assertEqual(dependency_evidence._blanked(escaped, edits), "# \nENV TOKEN \n\nENV PASSWORD=\n")

    def test_a_kubernetes_secret_inside_a_list_is_blanked_at_any_depth_in_either_order_and_form(self):
        text = (
            "apiVersion: v1\nkind: List\nitems:\n"
            "  - apiVersion: v1\n    kind: Service\n    metadata: {name: orders}\n"
            "  - apiVersion: v1\n    data:\n      connection: aHVudGVyMg==\n    kind: Secret\n"
            "    metadata:\n      name: db\n"
            '  - {apiVersion: v1, data: {connection: aHVu}, kind: "Secret"}\n'
            "  - apiVersion: v1\n    kind: List\n    items:\n"
            '      - kind: Secret\n        stringData: {url: "postgres://db"}\n'
            "  - kind: ConfigMap\n    data: {url: http://orders}\n"
        )
        expected = (
            "apiVersion: v1\nkind: List\nitems:\n"
            "  - apiVersion: v1\n    kind: Service\n    metadata: {name: orders}\n"
            '  - apiVersion: ""\n    data:\n      connection: ""\n    kind: ""\n'
            '    metadata:\n      name: ""\n'
            '  - {apiVersion: "", data: {connection: ""}, kind: ""}\n'
            "  - apiVersion: v1\n    kind: List\n    items:\n"
            '      - kind: ""\n        stringData: {url: ""}\n'
            "  - kind: ConfigMap\n    data: {url: http://orders}\n"
        )
        self.assertBlanked("k8s/list.yaml", text, expected)

    def test_the_item_after_a_flag_naming_a_secret_is_blanked_in_every_sequence(self):
        text = (
            "services:\n  db:\n"
            '    command: ["--password", "x", "--host", "h", "--token=t", "-api-key", [k], after]\n'
            "    entrypoint:\n      - mysqld\n      - --password\n      - hunter2\n      - --port\n      - '3306'\n"
        )
        expected = (
            "services:\n  db:\n"
            '    command: ["--password", "", "--host", "h", "--token=", "-api-key", [""], after]\n'
            "    entrypoint:\n      - mysqld\n      - --password\n      - \"\"\n      - --port\n      - '3306'\n"
        )
        self.assertBlanked("compose.yaml", text, expected)
        self.assertBlanked(
            "compose.yaml",
            'a:\n  command: ["curl", "--user", "u:p"]\n  entrypoint:\n    - curl\n    - -u\n    - "bot:pw"\n',
            'a:\n  command: ["curl", "--user", "u:"]\n  entrypoint:\n    - curl\n    - -u\n    - "bot:"\n',
        )
        self.assertBlanked(
            "appsettings.json",
            '{"Args": ["--password", "x", "--host", "h", "--token", ["y"], "z"], "Flag": "--password", "B": "b"}',
            '{"Args": ["--password", "", "--host", "h", "--token", [""], "z"], "Flag": "--password", "B": "b"}',
        )
        self.assertBlanked(
            "pyproject.toml",
            'args = ["--password", "x", "--host", "h", "-api-key", ["y"], "z"]\nflag = "--token"\nb = "b"\n',
            'args = ["--password", "", "--host", "h", "-api-key", [""], "z"]\nflag = "--token"\nb = "b"\n',
        )

    def test_a_string_item_or_env_line_that_is_only_a_secret_key_and_its_value_has_all_of_the_value_blanked(self):
        text = (
            "services:\n  db:\n    environment:\n      - POSTGRES_PASSWORD=correct horse battery staple\n"
            '      - "API_TOKEN=a b c"\n      - \'SECRET=x y\'\n      - HOST=db host\n      - PASSWORD="q r"\n'
            "    labels: [API_KEY=a b, z]\n    command: TOKEN=abc curl https://x/y\n"
        )
        expected = (
            "services:\n  db:\n    environment:\n      - POSTGRES_PASSWORD=\n"
            '      - "API_TOKEN="\n      - \'SECRET=\'\n      - HOST=db host\n      - PASSWORD=""\n'
            "    labels: [API_KEY=, z]\n    command: TOKEN= curl https://x/y\n"
        )
        self.assertBlanked("compose.yaml", text, expected)  # a command keeps all but the value's first word
        self.assertBlanked("a.json", '{"Env": ["DB_PASSWORD=a b", "X=y z"]}', '{"Env": ["DB_PASSWORD=", "X=y z"]}')
        self.assertBlanked(
            "CNAME", "DB_PASSWORD=correct horse\nHOST=a b\nrun TOKEN=x y\n", "DB_PASSWORD=\nHOST=a b\nrun TOKEN= y\n"
        )

    def test_the_password_of_a_user_flag_is_blanked_and_its_user_kept(self):
        text = "curl -u bot:pw https://h\ncurl --user=bot:pw x\ncurl -ubot:pw\ncurl -u 'bot:p'\ncurl --user bot https://x\n"
        expected = (
            "curl -u bot: https://h\ncurl --user=bot: x\ncurl -ubot:\ncurl -u 'bot:'\ncurl --user bot https://x\n"
        )
        self.assertBlanked("CNAME", text, expected)

    def test_a_key_is_secret_by_the_word_list_lower_cased_without_separators(self):
        secret = ["DB_PASSWORD", "passwd", "MYSQL_PWD", "client-secret", "AccessToken", "aws.credentials"]
        secret += ["ApiKeys", "private_key", "Storage.AccountKey", "SIGNING_KEY", "key", "Pass", "sig", "'token'"]
        # `pass` and `sig` as a word of the key, however it is split.
        secret += ["SMTP_PASS", "smtpPass", "mail.pass", "REDIS-PASS", "APIPass", "db_pass2", "PASSWORD", "db_pwd"]
        secret += ["x-sig", "Authorization", "Proxy-Authorization", "gpg.passphrase"]
        kept = ["keyboard", "keys", "passage", "bypass", "signature", "name", "url", "ORDERS_API_URL"]
        kept += ["PASSPORT_URL", "passportUrl", "compass", "BYPASS_CACHE", "signature_url", "Passenger"]
        kept += ["authorization_endpoint", "authorizationUrl"]
        # A key whose last word is `version` names a version, however it is split.
        kept += ["awsSecretsManagerVersion", "aws-secretsmanager.version", "jwtTokenVersion", "TOKEN_VERSION"]
        secret += ["versionToken", "version_password"]
        for key in secret:
            self.assertTrue(dependency_evidence._secret(key), key)
        for key in kept:
            self.assertFalse(dependency_evidence._secret(key), key)
        text = "".join(f"{key}: v\n" for key in secret + kept)
        expected = "".join(f'{key}: ""\n' for key in secret) + "".join(f"{key}: v\n" for key in kept)
        self.assertBlanked("application.yml", text, expected)

    def test_quoted_pairs_connection_strings_urls_and_bearer_tokens_inside_any_value(self):
        text = (
            'jaas: org.apache.kafka.common.security.plain.PlainLoginModule required username="u" password="pw";\n'
            "storage: DefaultEndpointsProtocol=https;AccountName=acme;AccountKey=abc+/==;EndpointSuffix=core.windows.net\n"
            "blob: https://acme.blob.core.windows.net/c?sv=2022-11-02&sig=abc%3D&se=2026\n"
            "dsn: https://abc123@o1.ingest.sentry.io/42\n"
            "db: postgres://admin:pw@db:5432/app\n"
            "header: 'Authorization: Bearer eyJ.abc'\n"
            "image: docker://alpine@sha256:0123abcd\n"
            "git: ssh://git@github.com/acme/tools.git\n"
        )
        expected = (
            'jaas: org.apache.kafka.common.security.plain.PlainLoginModule required username="u" password="";\n'
            "storage: DefaultEndpointsProtocol=https;AccountName=acme;AccountKey=;EndpointSuffix=core.windows.net\n"
            "blob: https://acme.blob.core.windows.net/c?sv=2022-11-02&sig=&se=2026\n"
            "dsn: https://o1.ingest.sentry.io/42\n"
            "db: postgres://db:5432/app\n"
            "header: 'Authorization: '\n"
            "image: docker://alpine@sha256:0123abcd\n"
            "git: ssh://github.com/acme/tools.git\n"
        )
        self.assertBlanked("application.yml", text, expected)

    def test_a_kubernetes_env_name_blanks_the_value_after_it(self):
        text = (
            "spec:\n  containers:\n    - name: api\n      env:\n"
            "        - name: DB_PASSWORD\n          value: hunter2\n"
            '        - name: "STRIPE_KEY"\n          # the key\n          value: "sk_live"\n'
            "        - name: ORDERS_URL\n          value: http://orders\n"
            "        - name: API_TOKEN\n          valueFrom:\n            configMapKeyRef: {name: c, key: k}\n"
            "        - name: NEXT\n          value: kept\n"
        )
        expected = (
            "spec:\n  containers:\n    - name: api\n      env:\n"
            '        - name: DB_PASSWORD\n          value: ""\n'
            '        - name: "STRIPE_KEY"\n          #  \n          value: ""\n'
            "        - name: ORDERS_URL\n          value: http://orders\n"
            '        - name: API_TOKEN\n          valueFrom:\n            configMapKeyRef: {name: c, key: ""}\n'
            "        - name: NEXT\n          value: kept\n"
        )
        self.assertBlanked("k8s/deploy.yaml", text, expected)

    def test_a_kubernetes_secret_document_is_sent_as_empty_lines_and_the_others_are_kept(self):
        service = "apiVersion: v1\nkind: Service\nmetadata:\n  name: orders\n"
        secret = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: db\nstringData:\n  url: postgres://db\n"
        text = f"{service}---\n{secret}--- # next\n{service}"
        self.assertBlanked("k8s/all.yaml", text, f"{service}---\n" + "\n" * 6 + f"--- # next\n{service}")
        self.assertBlanked("k8s/secret.yaml", secret, "\n" * 6)
        quoted = "kind: 'Secret'  # db\napiVersion: v1\n"
        self.assertBlanked("k8s/q.yaml", quoted, "\n\n")
        self.assertBlanked("k8s/sealed.yaml", "kind: SealedSecret\n", "kind: SealedSecret\n")

    def test_a_secret_block_scalar_is_blanked_whole(self):
        text = "tls:\n  privateKey: |\n    -----BEGIN KEY-----\n    a: b\n\n    c\n  cert: x\n"
        self.assertBlanked("values.yaml", text, 'tls:\n  privateKey: |\n    ""\n    ""\n\n    ""\n  cert: x\n')

    def test_blanking_is_linear_on_megabyte_inputs(self):
        size = 1 << 20
        cases = {
            "colons.yaml": "k: " + "a: " * (size // 3),
            "block.yaml": "password:\n  " + "x: " * (size // 3) + "\n",
            "spaces.yaml": "token: a" + " " * size + "b\n",
            "comments.yaml": "token: a" + " #" * (size // 2) + "\n",
            "lines.yaml": "password:\n" + "  - a: b\n" * (size // 9),
            "names.yaml": "- name: DB_PASSWORD\n" * (size // 20),
            "application.properties": "a=" * (size // 2),
            ".env.example": 'TOKEN="' * (size // 7),
            "appsettings.json": '{"a": "' + "Password=x;" * (size // 11) + '"}',
            "CNAME": "://a:b" * (size // 6) + "Bearer " * (size // 7),
            "nested.yaml": "a: " + "[" * (size // 2) + "\nb: " + "{a: " * (size // 8),
            "flow.yaml": "password: [" + "a, " * (size // 3) + "]",
            "quotes.yaml": "a: '" + "''" * (size // 2),
            "continued.properties": "token=a\\\n" * (size // 9),
            "pyproject.toml": "a = " + "[" * (size // 2) + "\nb = " + "{a = " * (size // 8),
            "strings.toml": 'token = """' + '\\"' * (size // 2),
            "setup.cfg": "password =\n" + "  x\n" * (size // 4),
            "pom.xml": "<password>" + "<a>" * (size // 3),
            "tags.xml": "<a " + "b='c' " * (size // 6),
            "package-lock.json": '{"a": "' + "Bearer x " * (size // 9) + '"}',
            "argv.yaml": "a:\n" + "  - --password\n" * (size // 15) + "b: [" + '"--token", ' * (size // 11) + "]",
            "secrets.yaml": "items:\n" + "  - kind: Secret\n    data:\n      a: b\n" * (size // 36),
            "nested-secrets.yaml": "kind: Secret\n" + "a: {kind: Secret, b: " * (size // 21),
            "argv.json": "[" + '"--token", ' * (size // 11) + "]",
        }
        for name, text in cases.items():
            with self.subTest(name):
                started = time.monotonic()
                dependency_evidence.blank_secrets(name, text)
                self.assertLess(time.monotonic() - started, 5, "a 48 KB line once took 11.6 s")
        for text in ("ENV TOKEN a \\\n" * (size // 13), "RUN <<A <<B\n" * (size // 12), "ENV " + "'" * size):
            started = time.monotonic()
            dependency_evidence._dockerfile_edits(text)
            self.assertLess(time.monotonic() - started, 5)


class TestPathTests(unittest.TestCase):
    def test_one_rule_for_folders_and_file_names_case_sensitively(self):
        tests = [
            "test/a.py",
            "a/tests/b.ts",
            "src/__tests__/x.js",
            "a/fixture/b.json",
            "fixtures/x.cs",
            "src/__fixtures__/a.ts",
            "__mocks__/fs.js",
            "e2e/login.ts",
            "bench/b.go",
            "app/src/androidTest/java/A.kt",
            "src/Orders.Tests/Fixtures.cs",
            "src/Orders.Test/A.cs",
            "src/Orders.IntegrationTests/A.cs",
            "conftest.py",
            "a/test_util.py",
            "src/a.test.tsx",
            "src/a.spec.js",
            "src/a.test.mts",
            "pkg/a_test.py",
            "pkg/a_test.go",
            "lib/w_test.dart",
            "n/t_test.cc",
            "n/t_test.cpp",
            "n/t_test.cxx",
            "n/t_unittest.cc",
            "n/t_unittest.cpp",
            "n/t_unittest.cxx",
            "src/OrderTest.java",
            "src/OrderTests.kt",
            "src/Order2Test.cs",
            "src/AuthTest.php",
        ]
        code = [
            "src/testing/helpers.py",
            "src/Test.java",
            "src/Tests.cs",
            "src/Contest/Entry.cs",
            "src/Contest.java",
            "Orders.Tests.Data/a.cs",
            "src/UnitTests/a.cs",
            "Tests/a.py",
            "TEST/a.py",
            "src/attest.py",
            "src/a.test",
            "src/OrderTest.py",
            "src/order_test.rb",
            "src/_Test.java",
            "a/testdata/x.json",
            "examples/a.py",
            # Real packages ship code in spec/ folders, and these are no test in any language.
            "spec/a_spec.rb",
            "specs/a.ts",
            "a/test_util.go",
            "src/test_data.json",
            "src/a.spec.rb",
            "src/a.test.json",
            # A name ends at the end of the path, not before a line end in it.
            "src/OrderTest.java\n",
            "tests\n/a.py",
        ]
        self.assertEqual([p for p in tests if not dependency_evidence.TESTS.search(p)], [])
        self.assertEqual([p for p in code if dependency_evidence.TESTS.search(p)], [])


class FitTests(unittest.TestCase):
    def test_lines_then_configuration_files_then_statements_then_package_manifests_from_the_end_no_more_than_needed(
        self,
    ):
        rng = random.Random(190)

        def noise() -> str:
            return rng.randbytes(1500).hex()

        lines = {f"src/m{i}.py": [[3, f"url = '/{noise()}'"]] for i in range(3)}
        lines |= {"Dockerfile": [[2, f"RUN curl {noise()}"]]}
        statements = {f"src/m{i}.py": [[1, f"import {noise()}"]] for i in range(4)}
        statements |= {"Dockerfile": [[1, f"RUN pip install {noise()}"]], "src/a.ts": [[1, f"import '{noise()}'"]]}
        manifests = {"a/package.json": noise(), "b/compose.yaml": noise(), "z/pom.xml": noise(), "k8s/a.yaml": noise()}
        paths = sorted([*statements, *manifests, "README.md"])
        evidence = {"paths": paths, "manifests": manifests, "statements": statements, "lines": lines, "left_out": []}
        order = [("lines", "src/m2.py"), ("lines", "src/m1.py"), ("lines", "src/m0.py"), ("lines", "Dockerfile")]
        order += [("manifests", "k8s/a.yaml"), ("manifests", "b/compose.yaml")]
        order += [("statements", path) for path in ["src/m3.py", "src/m2.py", "src/m1.py", "src/m0.py", "src/a.ts"]]
        order += [("statements", "Dockerfile"), ("manifests", "z/pom.xml"), ("manifests", "a/package.json")]

        def without(count: int) -> dict:
            dropped = set(order[:count])
            kept = {
                field: {path: value for path, value in evidence[field].items() if (field, path) not in dropped}
                for field in ("manifests", "statements", "lines")
            }
            return {"paths": paths, **kept, "left_out": sorted({path for _, path in dropped})}

        def size(candidate: dict) -> int:
            return len(json.dumps(candidate))

        def under(budget: int):
            return lambda candidate: size(candidate) <= budget

        self.assertIs(dependency_evidence.fit(evidence, under(size(evidence))), evidence)
        seen = set()
        for budget in range(size(evidence) - 1, size(without(len(order))), -500):
            fitted = dependency_evidence.fit(evidence, under(budget))
            count = next(count for count in range(len(order) + 1) if fitted == without(count))
            seen.add(count)
            self.assertEqual(list(fitted), ["paths", "manifests", "statements", "lines", "left_out"])
            self.assertLessEqual(size(fitted), budget)
            self.assertGreater(size(without(count - 1)), budget, "one drop fewer would not fit")
        self.assertEqual(seen, set(range(1, len(order) + 1)))
        self.assertEqual(dependency_evidence.fit(evidence, under(10)), without(len(order)), "as close as it gets")
        # Package evidence that fits once every file's lines went loses nothing else.
        self.assertEqual(dependency_evidence.fit(evidence, under(size(without(len(lines))))), without(len(lines)))


if __name__ == "__main__":
    unittest.main()
