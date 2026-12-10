"""Whole-output cases for interface_facts.collect: each `interface_facts_cases/<setup>/repo/` is copied to a temp
dir and tracked in a fresh git repository, then an untracked file, an untracked folder and an ignored file are
added. `collect` must give exactly `interface_facts_cases/<setup>/facts.json`. See interface_facts_cases/README.md.
"""

from __future__ import annotations

import json
import random
import shutil
import string
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import interface_facts  # noqa: E402
from test_interface_facts import _checkout  # noqa: E402

CASES = Path(__file__).resolve().parent / "interface_facts_cases"
SETUPS = sorted(p.name for p in CASES.iterdir() if (p / "repo").is_dir())


def _case_checkout(setup: str, root: Path) -> Path:
    """`<setup>/repo` (symlinks kept) tracked at `root`, plus files that are in the worktree but not tracked."""
    shutil.copytree(CASES / setup / "repo", root, symlinks=True)
    _checkout({}, root)
    (root / "untracked_extra.py").write_text("import untracked_dep\n")
    (root / "untracked_dir").mkdir()
    (root / "untracked_dir" / "package.json").write_text('{"name": "untracked"}\n')
    (root / "debug.log").write_text("ignored by .gitignore\n")  # every case's .gitignore has *.log
    return root


def _canon(facts: dict) -> str:
    return json.dumps(facts, sort_keys=True)


def _random_python(rng: random.Random, lines: int) -> bytes:
    """High-entropy import statements, so xz cannot squeeze them."""
    out = ["import m" + "".join(rng.choices(string.ascii_lowercase + string.digits + "_", k=40)) for _ in range(lines)]
    return ("\n".join(out) + "\n").encode()


def _random_requirements(rng: random.Random, lines: int) -> bytes:
    out = ["p" + "".join(rng.choices(string.ascii_lowercase + string.digits, k=40)) + "==1.0" for _ in range(lines)]
    return ("\n".join(out) + "\n").encode()


class CaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_facts_exact(self):
        for setup in SETUPS:
            with self.subTest(setup=setup):
                expected = json.loads((CASES / setup / "facts.json").read_text(encoding="utf-8"))
                got = interface_facts.collect(_case_checkout(setup, self.tmp / setup))
                if _canon(got) != _canon(expected):
                    # A readable diff before the byte comparison fails.
                    self.assertEqual(sorted(got), sorted(expected), "top-level keys")
                    self.assertEqual(got["version"], expected["version"])
                    self.assertEqual(got["paths"], expected["paths"])
                    self.assertEqual(got["left_out"], expected["left_out"])
                    self.assertEqual(sorted(got["manifests"]), sorted(expected["manifests"]), "manifest paths")
                    for k in expected["manifests"]:
                        self.assertEqual(got["manifests"][k], expected["manifests"][k], f"manifest text of {k}")
                    self.assertEqual(sorted(got["statements"]), sorted(expected["statements"]), "files with statements")
                    for k in expected["statements"]:
                        self.assertEqual(got["statements"][k], expected["statements"][k], f"statements of {k}")
                self.assertEqual(_canon(got), _canon(expected))

    def test_untracked_and_ignored_never_count(self):
        for setup in SETUPS:
            with self.subTest(setup=setup):
                blob = _canon(interface_facts.collect(_case_checkout(setup, self.tmp / setup)))
                for name in ("untracked_extra.py", "untracked_dir/package.json", "debug.log", "untracked_dep"):
                    self.assertNotIn(name, blob)

    def test_deterministic(self):
        """Same checkout twice, and the same tree checked out at another place: the same bytes."""
        for setup in SETUPS:
            with self.subTest(setup=setup):
                a = _case_checkout(setup, self.tmp / "a" / setup)
                b = _case_checkout(setup, self.tmp / "b" / setup)
                first = _canon(interface_facts.collect(a))
                self.assertEqual(_canon(interface_facts.collect(a)), first)
                self.assertEqual(_canon(interface_facts.collect(b)), first)

    def test_shape(self):
        """Invariants of every facts.json, independent of the exact expectation."""
        for setup in SETUPS:
            with self.subTest(setup=setup):
                got = interface_facts.collect(_case_checkout(setup, self.tmp / setup))
                self.assertEqual(set(got), {"version", "paths", "manifests", "statements", "left_out"})
                self.assertEqual(got["version"], 1)
                self.assertEqual(got["paths"], sorted(set(got["paths"])))
                self.assertEqual(got["left_out"], sorted(got["left_out"]))
                kept = set(got["paths"])
                self.assertLessEqual(set(got["manifests"]), kept)
                self.assertLessEqual(set(got["statements"]), kept)
                for path, sts in got["statements"].items():
                    self.assertTrue(sts, f"{path} has an empty statement list (a file with none has no key)")
                    lines = [ln for ln, _ in sts]
                    self.assertEqual(lines, sorted(lines))
                    for ln, text in sts:
                        self.assertTrue(isinstance(ln, int) and ln >= 1, (path, ln))
                        self.assertTrue(isinstance(text, str) and text == text.strip(), (path, text))

    def test_manifest_over_8mb_left_out(self):
        """Over 8,000,000 bytes: not sent, listed in left_out, still a path. Exactly 8,000,000: sent."""
        cap = interface_facts.MAX_MANIFEST_BYTES
        line = b"requests==2.32.3\n"
        exact = (line * (cap // len(line) + 1))[:cap]
        over = exact + b"\n"
        checkout = _checkout(
            {
                "requirements.txt": exact,
                "requirements-big.txt": over,
                "app.py": b"import requests\n",
                ".gitignore": b"*.log\n",
            },
            self.tmp / "big",
        )
        got = interface_facts.collect(checkout)
        self.assertEqual(got["paths"], [".gitignore", "app.py", "requirements-big.txt", "requirements.txt"])
        self.assertIn("requirements-big.txt", got["left_out"])
        self.assertNotIn("requirements-big.txt", got["manifests"])
        self.assertEqual(got["manifests"]["requirements.txt"], exact.decode())
        self.assertNotIn("requirements.txt", got["left_out"])
        self.assertEqual(got["statements"], {"app.py": [[1, "import requests"]]})

    def _check_drop_order(self, got: dict, code_files: list[str], test_files: list[str], manifests: list[str]):
        """Tests first, then other code in reverse path order, then manifests in reverse path order.

        The size itself is measured on the facts as the Action sends them (its own xz preset), so it is not
        measured here: the fixtures are high-entropy, so which groups must go does not depend on the preset, and
        the order is what is asserted."""
        left = set(got["left_out"])
        self.assertEqual(got["left_out"], sorted(got["left_out"]))
        # Every left-out path keeps its place in `paths` and sends nothing.
        for p in left:
            self.assertIn(p, got["paths"])
            self.assertNotIn(p, got["statements"])
            self.assertNotIn(p, got["manifests"])
        # What is not left out is sent whole.
        for p in code_files + test_files:
            self.assertNotEqual(p in left, p in got["statements"], p)
        for p in manifests:
            self.assertNotEqual(p in left, p in got["manifests"], p)
        dropped_code = [p for p in code_files if p in left]
        dropped_tests = [p for p in test_files if p in left]
        dropped_manifests = [p for p in manifests if p in left]
        if dropped_code:
            self.assertEqual(
                dropped_tests, test_files, "a non-test code file was dropped while a test file kept its statements"
            )
            # Reverse path order: the dropped code files are the last ones in path order.
            self.assertEqual(dropped_code, sorted(code_files)[len(code_files) - len(dropped_code) :])
        if dropped_manifests:
            self.assertEqual((dropped_tests, dropped_code), (test_files, code_files), "a manifest went before all code")
            self.assertEqual(dropped_manifests, sorted(manifests)[len(manifests) - len(dropped_manifests) :])

    def test_size_cap_drops_tests_then_code_in_reverse_order(self):
        rng = random.Random(20261210)
        files: dict[str, bytes] = {
            ".gitignore": b"*.log\n",
            "requirements.txt": b"requests==2.32.3\n",
            "pyproject.toml": b'[project]\nname = "big"\nversion = "1.0.0"\n',
        }
        # ~200 KB of high-entropy statements per file: 17 test files (~1.8 MB compressed) and 51 code
        # files (~5.3 MB compressed). Dropping every test file is not enough; dropping all code would be.
        test_files = [
            "tests/test_a.py",
            "tests/unit/b.py",
            "pkg/c_test.py",
            "pkg/test_d.py",
            "spec/e.py",
            "specs/f.py",
            "pkg/e2e/g.py",
            "pkg/fixtures/h.py",
            "pkg/fixture/i.py",
            "pkg/__fixtures__/j.py",
            "pkg/__mocks__/k.py",
            "pkg/l.test.py",
            "conftest.py",
            "pkg/bench/m.py",
            "Acme.Tests/n.py",
            "pkg/o.spec.py",
            "Acme.IntegrationTests/q.py",
        ]
        # `testing/` is no test folder (real packages ship it as code): pkg/testing/p.py counts as code.
        code_files = [f"pkg/{chr(97 + i % 26)}{i:03d}/mod.py" for i in range(50)] + ["pkg/testing/p.py"]
        for p in test_files + code_files:
            files[p] = _random_python(rng, 4000)
        got = interface_facts.collect(_checkout(files, self.tmp / "huge"))
        self.assertTrue(all(interface_facts.TESTS.search(p) for p in test_files))
        self.assertFalse(any(interface_facts.TESTS.search(p) for p in code_files))
        manifests = ["pyproject.toml", "requirements.txt"]
        self._check_drop_order(got, sorted(code_files), sorted(test_files), manifests)
        self.assertLessEqual(set(test_files), set(got["left_out"]), "every test file goes before any code file")
        self.assertTrue(
            any(p in got["left_out"] for p in code_files), "the fixture is built to need code files dropped too"
        )
        self.assertFalse(any(p in got["left_out"] for p in manifests), "manifests go last; they were not needed here")
        self.assertEqual(got["paths"], sorted(files))

    def test_size_cap_drops_manifests_last_in_reverse_order(self):
        rng = random.Random(1210)
        files: dict[str, bytes] = {
            ".gitignore": b"*.log\n",
            "app.py": b"import requests\n",
            "tests/test_app.py": b"import pytest\n",
        }
        # Five ~1.9 MB high-entropy requirements files: about 5.5 MB compressed, each under 8 MB.
        manifests = [f"requirements-{c}.txt" for c in "abcde"]
        for p in manifests:
            files[p] = _random_requirements(rng, 42000)
        got = interface_facts.collect(_checkout(files, self.tmp / "manifests"))
        self._check_drop_order(got, ["app.py"], ["tests/test_app.py"], manifests)
        self.assertIn("app.py", got["left_out"])
        self.assertIn("tests/test_app.py", got["left_out"])
        self.assertIn("requirements-e.txt", got["left_out"], "manifests go in reverse path order")
        self.assertIn("requirements-a.txt", got["manifests"])


if __name__ == "__main__":
    unittest.main()
