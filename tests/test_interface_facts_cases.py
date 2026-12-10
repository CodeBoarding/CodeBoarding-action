"""Whole-output cases for interface_facts.collect: each `interface_facts_cases/<setup>/repo/` is copied to a temp
dir with an ignored file and tracked in a fresh git repository, then an untracked file and an untracked folder are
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
    # Before `git add -A`, so only the case's .gitignore (every one has *.log) keeps it out of the index.
    (root / "debug.log").write_text("ignored by .gitignore\n")
    _checkout({}, root)
    (root / "untracked_extra.py").write_text("import untracked_dep\n")
    (root / "untracked_dir").mkdir()
    (root / "untracked_dir" / "package.json").write_text('{"name": "untracked"}\n')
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
                        # A step file's install lines are sent as they are, indentation included.
                        bare = text.strip("\r\n") if interface_facts.STEP_FILES.search(path) else text.strip()
                        self.assertTrue(isinstance(text, str) and text == bare, (path, text))

    def test_size_cap_drops_statements_then_manifests_in_reverse_path_order(self):
        """One end-to-end cut at the real limit: code and step files lose their statements first, then manifests,
        each in reverse path order. A test path sends nothing, so it is never left out. The exact cut is pinned
        by FitTests in test_interface_facts.py."""
        rng = random.Random(20261210)
        files: dict[str, bytes] = {".gitignore": b"*.log\n", "tests/test_app.py": _random_python(rng, 4000)}
        # ~1.1 MB compressed of statements, and five ~1.9 MB high-entropy requirements files of about 1.1 MB
        # compressed each: every statement and the last manifests must go, not the first.
        programs = [f"pkg/m{i}.py" for i in range(10)]
        for path in programs:
            files[path] = _random_python(rng, 4000)
        programs.append("Dockerfile")
        files["Dockerfile"] = b"".join(
            b"RUN pip install " + line + b"\n" for line in _random_requirements(rng, 4000).split()
        )
        manifests = [f"requirements-{c}.txt" for c in "abcde"]
        for path in manifests:
            files[path] = _random_requirements(rng, 42000)
        got = interface_facts.collect(_checkout(files, self.tmp / "huge"))
        self.assertEqual(got["paths"], sorted(files))
        self.assertNotIn("tests/test_app.py", got["left_out"] + list(got["statements"]))
        self.assertEqual(got["statements"], {}, "every statement goes before any manifest")
        dropped = [path for path in manifests if path in got["left_out"]]
        self.assertTrue(dropped, "the fixture is built to need manifests dropped too")
        self.assertEqual(dropped, manifests[len(manifests) - len(dropped) :], "manifests go in reverse path order")
        self.assertEqual(sorted(got["manifests"]), manifests[: len(manifests) - len(dropped)])
        self.assertEqual(got["left_out"], sorted(programs + dropped))


if __name__ == "__main__":
    unittest.main()
