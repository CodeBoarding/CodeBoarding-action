"""Unit tests for dependency_evidence.py: which tracked files count, the manifests, the statements per language,
the fit to both of the request's limits and the same bytes for the same checkout."""

import json
import os
import random
import subprocess
import sys
import tempfile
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
    return dependency_evidence._statements(name, text)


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
        self.assertEqual((evidence["left_out"], evidence["statements"]), ([], {}))
        self.assertEqual(sorted(evidence), ["left_out", "manifests", "paths", "statements"], "no version of its own")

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
        evidence |= {"statements": {}, "left_out": []}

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
                [20, 'import data from "./data.json" with { type: "json" };'],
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
    def test_statements_go_first_then_manifests_each_from_the_end_and_no_more_than_needed(self):
        rng = random.Random(190)

        def noise() -> str:
            return rng.randbytes(1500).hex()

        statements = {f"src/m{i}.py": [[1, f"import {noise()}"]] for i in range(4)}
        statements |= {"Dockerfile": [[1, f"RUN pip install {noise()}"]], "src/a.ts": [[1, f"import '{noise()}'"]]}
        manifests = {"a/package.json": noise(), "b/package.json": noise()}
        paths = sorted([*statements, *manifests, "README.md"])
        evidence = {"paths": paths, "manifests": manifests, "statements": statements, "left_out": []}
        order = ["src/m3.py", "src/m2.py", "src/m1.py", "src/m0.py", "src/a.ts", "Dockerfile"]
        order += ["b/package.json", "a/package.json"]

        def without(count: int) -> dict:
            dropped = set(order[:count])
            return {
                **evidence,
                "manifests": {path: text for path, text in manifests.items() if path not in dropped},
                "statements": {path: found for path, found in statements.items() if path not in dropped},
                "left_out": sorted(dropped),
            }

        def size(candidate: dict) -> int:
            return len(json.dumps(candidate))

        def under(budget: int):
            return lambda candidate: size(candidate) <= budget

        self.assertIs(dependency_evidence.fit(evidence, under(size(evidence))), evidence)
        seen = set()
        for budget in range(size(evidence) - 1, size(without(len(order))), -500):
            fitted = dependency_evidence.fit(evidence, under(budget))
            count = len(fitted["left_out"])
            seen.add(count)
            self.assertEqual(fitted, without(count), budget)
            self.assertLessEqual(size(fitted), budget)
            self.assertGreater(size(without(count - 1)), budget, "one drop fewer would not fit")
        self.assertEqual(seen, set(range(1, len(order) + 1)))
        self.assertEqual(dependency_evidence.fit(evidence, under(10)), without(len(order)), "as close as it gets")


if __name__ == "__main__":
    unittest.main()
