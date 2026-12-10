"""Unit tests for interface_facts.py: which tracked files count, the manifests, the statements per language,
the fit to the compressed limit and the same bytes for the same checkout."""

import json
import lzma
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import interface_facts  # noqa: E402


def _checkout(files: dict, root: Path) -> Path:
    """A git checkout at `root` whose index holds `files` (text, or bytes as they are)."""
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def _statements(name: str, text: str) -> list[list]:
    return interface_facts._statements(name, text)


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"

    def test_tracked_paths_manifests_and_what_is_left_out(self):
        manifests = [
            ".circleci/config.yml",
            ".github/workflows/ci.yml",
            "Directory.Packages.props",
            "Dockerfile.dev",
            "Jenkinsfile",
            "app/build.gradle.kts",
            "app/gradle.properties",
            "app/gradle/libs.versions.toml",
            "package.json",
            "packages.lock.json",
            "poetry.lock",
            "pom.xml",
            "pyproject.toml",
            "requirements-dev.txt",
            "scripts/install.sh",
            "src/App/App.csproj",
            "tsconfig.base.json",
            "uv.lock",
            "web/package-lock.json",
            "web/yarn.lock",
        ]
        others = ["README.md", "src/data.json", "deploy.cfg", "src/types.d.ts", "web/app.min.js", "docs/x.py"]
        # A lockfile pinning a test's or an example's dependencies is no product's: it is a path and nothing else.
        others += ["tests/fixtures/app/package-lock.json", "examples/demo/uv.lock", "examples/demo/pyproject.toml"]
        others += ["src/Orders.Tests/packages.lock.json", "web/e2e/yarn.lock", "pkg/bench/poetry.lock"]
        vendored = ["node_modules/n/index.js", "vendor/v.py", ".venv/x.py", "dist/index.js", "a/build/lib/a.py"]
        vendored += ["third_party/t/package.json", "pkg/site-packages/s.py", "bower_components/b.js", "venv/v.py"]
        files = {name: "{}" for name in manifests + others + vendored}
        files["deep/.github/workflows/not-ci.yml"] = "x"  # workflows count only where GitHub reads them
        files["binary.py"] = b"\xff\xfe"
        root = _checkout(files, self.root)
        (root / "link.py").symlink_to(root / "README.md")
        (root / "linked").symlink_to(root / "src", target_is_directory=True)
        subprocess.run(["git", "-C", str(root), "add", "link.py", "linked"], check=True)
        (root / "untracked.py").write_text("import x\n")
        facts = interface_facts.collect(root)
        self.assertEqual(facts["paths"], sorted(manifests + others + ["deep/.github/workflows/not-ci.yml"]))
        self.assertEqual(sorted(facts["manifests"]), sorted(manifests + ["examples/demo/pyproject.toml"]))
        self.assertEqual((facts["version"], facts["left_out"], facts["statements"]), (1, [], {}))

    def test_a_manifest_over_the_limit_is_a_path_left_out(self):
        root = _checkout({"package-lock.json": "x" * 20, "package.json": "{}"}, self.root)
        with mock.patch.object(interface_facts, "MAX_MANIFEST_BYTES", 10):
            facts = interface_facts.collect(root)
        self.assertEqual(
            (facts["paths"], facts["left_out"]), (["package-lock.json", "package.json"], ["package-lock.json"])
        )
        self.assertEqual(facts["manifests"], {"package.json": "{}"})

    def test_manifest_and_statement_text_keep_their_line_ends_and_byte_order_mark(self):
        root = _checkout(
            {
                "package.json": b'\xef\xbb\xbf{\r\n  "name": "a"\r\n}\r\n',
                "a.ts": b'\xef\xbb\xbfimport {\r\n  x,\r\n} from "y";\r\n',
                "b.py": b"from y import (\r\n    x,\r\n)\r\n",
            },
            self.root,
        )
        facts = interface_facts.collect(root)
        self.assertEqual(facts["manifests"], {"package.json": '\ufeff{\r\n  "name": "a"\r\n}\r\n'})
        self.assertEqual(
            facts["statements"],
            {"a.ts": [[1, 'import {\r\n  x,\r\n} from "y";']], "b.py": [[1, "from y import (\r\n    x,\r\n)"]]},
        )

    def test_the_same_checkout_gives_the_same_bytes_and_no_statement_no_key(self):
        root = _checkout({"b.ts": "import x from 'y'\n", "a.py": "x = 1\n", "c.min.js": "require('z')"}, self.root)
        first, second = interface_facts.collect(root), interface_facts.collect(root)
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
        self.assertEqual(_statements("old.py", text), [[2, "import legacy"], [3, "from x import y"]])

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


class TestPathTests(unittest.TestCase):
    def test_one_rule_for_folders_and_file_names_case_sensitively(self):
        tests = [
            "test/a.py",
            "a/tests/b.ts",
            "src/__tests__/x.js",
            "spec/a_spec.rb",
            "specs/a.ts",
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
            "a/test_util.go",
            "src/a.test.tsx",
            "src/a.spec.js",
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
        ]
        self.assertEqual([p for p in tests if not interface_facts.TESTS.search(p)], [])
        self.assertEqual([p for p in code if interface_facts.TESTS.search(p)], [])


class FitTests(unittest.TestCase):
    def test_tests_go_first_then_code_then_manifests_each_from_the_end_and_no_more_than_needed(self):
        def noise() -> str:
            return os.urandom(1500).hex()

        statements = {f"src/m{i}.py": [[1, f"import {noise()}"]] for i in range(4)}
        statements |= {"tests/test_a.py": [[1, f"import {noise()}"]], "src/a.test.ts": [[1, f"import '{noise()}'"]]}
        manifests = {"a/package.json": noise(), "b/package.json": noise()}
        paths = sorted([*statements, *manifests, "README.md"])
        facts = {"version": 1, "paths": paths, "manifests": manifests, "statements": statements, "left_out": []}
        order = ["tests/test_a.py", "src/a.test.ts", "src/m3.py", "src/m2.py", "src/m1.py", "src/m0.py"]
        order += ["b/package.json", "a/package.json"]

        def without(count: int) -> dict:
            dropped = set(order[:count])
            return {
                **facts,
                "manifests": {path: text for path, text in manifests.items() if path not in dropped},
                "statements": {path: found for path, found in statements.items() if path not in dropped},
                "left_out": sorted(dropped),
            }

        def size(candidate: dict) -> int:
            data = json.dumps(candidate, separators=(",", ":")).encode()
            return len(lzma.compress(data, preset=interface_facts.PRESET))

        self.assertIs(interface_facts.fit(facts, size(facts)), facts)
        seen = set()
        for budget in range(size(facts) - 1, size(without(len(order))), -500):
            fitted = interface_facts.fit(facts, budget)
            count = len(fitted["left_out"])
            seen.add(count)
            self.assertEqual(fitted, without(count), budget)
            self.assertLessEqual(size(fitted), budget)
            self.assertGreater(size(without(count - 1)), budget, "one drop fewer would not fit")
        self.assertEqual(seen, set(range(1, len(order) + 1)))
        self.assertEqual(interface_facts.fit(facts, 10), without(len(order)), "as close as it gets")


if __name__ == "__main__":
    unittest.main()
