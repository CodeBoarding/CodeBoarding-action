"""Smoke tests for scripts/analyze_repository.py — JSON contract parsing and mode dispatch."""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import analyze_repository as ar


class AnalyzeRepositoryTests(unittest.TestCase):
    def _analysis_json(self, base: Path) -> Path:
        path = base / "analysis.json"
        path.write_text(
            json.dumps({"metadata": {"commit_hash": "abc123", "depth_level": 2}}),
            encoding="utf-8",
        )
        return path

    def test_parse_cli_response_accepts_contract_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "analysis.json"
            out.write_text("ok", encoding="utf-8")
            payload = json.dumps({"analysis_path": "analysis.json", "requiresFullAnalysis": False, "reuse": "depth"})
            path, response = ar._parse_cli_response(payload, str(root))
            self.assertEqual(path, out)
            self.assertEqual(response["reuse"], "depth")

    def test_parse_cli_response_rejects_a_request_for_a_full_run(self) -> None:
        """With --depth-cap Core settles every difference itself; asking for a full run breaks the contract."""
        for value in (True, "maybe", None):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "analysis.json").write_text("x", encoding="utf-8")
                payload = json.dumps({"analysis_path": "analysis.json", "requiresFullAnalysis": value})
                with self.assertRaises(ar.AnalysisError):
                    ar._parse_cli_response(payload, str(root))

    def test_parse_cli_response_accepts_logs_before_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "analysis.json").write_text("x", encoding="utf-8")
            raw = "Analyzing repository...\n" + json.dumps(
                {"analysis_path": "analysis.json", "requiresFullAnalysis": False}, indent=2
            )
            path, _ = ar._parse_cli_response(raw, tmp)
            self.assertEqual(path, Path(tmp) / "analysis.json")

    def test_run_command_streams_stdout_to_action_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stderr = io.StringIO()
            command = [
                sys.executable,
                "-c",
                "import sys; print('Analyzing repository...'); "
                "print('{\"requiresFullAnalysis\": true}', flush=True); "
                "print('Final diagnostic', file=sys.stderr)",
            ]

            with patch("sys.stderr", stderr):
                stdout = ar._run_command(command, Path(tmp) / "out")

            self.assertIn("Analyzing repository...", stderr.getvalue())
            self.assertIn('{"requiresFullAnalysis": true}', stderr.getvalue())
            self.assertIn("Final diagnostic", stderr.getvalue())
            self.assertEqual(stdout, 'Analyzing repository...\n{"requiresFullAnalysis": true}\n')

    def _fail_with(self, exit_code: int, outputs: Path) -> ar.AnalysisError:
        command = [sys.executable, "-c", f"import sys; sys.exit({exit_code})"]
        with patch.dict("os.environ", {"GITHUB_OUTPUT": str(outputs)}), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(ar.AnalysisError) as caught:
                ar._run_command(command, outputs.parent / "out")
        return caught.exception

    def test_run_command_names_an_exhausted_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outputs = Path(tmp) / "github_output"

            error = self._fail_with(3, outputs)

            self.assertIn("quota is exhausted", str(error))
            self.assertEqual(outputs.read_text(encoding="utf-8"), f"failure_reason={error}\n")

    def test_engine_refusals_preserve_cores_recovery_message(self) -> None:
        messages = (
            (
                3,
                "Your CodeBoarding quota is exhausted. Buy a CodeBoarding license at "
                "https://codeboarding.org/pricing, or wait for your weekly reset.",
            ),
            (
                3,
                "The LLM provider's token or credit quota is exhausted. "
                "Add credits or raise the quota for this provider, then re-run.",
            ),
            (
                3,
                "The hosted LLM provider's quota is exhausted. "
                "This is a CodeBoarding service issue. Please try again later or contact CodeBoarding support.",
            ),
            (2, "Your openai API key was rejected (HTTP 401). Verify the key ending in '…a8dd' and try again."),
            (
                2,
                "CodeBoarding's hosted openrouter credentials were rejected (HTTP 401). This run used no key of "
                "yours: check that the workflow grants `id-token: write`, then re-run.",
            ),
        )
        for exit_code, message in messages:
            with self.subTest(exit_code=exit_code, message=message), tempfile.TemporaryDirectory() as tmp:
                outputs = Path(tmp) / "github_output"
                program = (
                    "import sys; "
                    f"print('ERROR [codeboarding_cli.main:140] CodeBoarding: ' + {message!r}, file=sys.stderr); "
                    "print('Additional unprefixed guidance', file=sys.stderr); "
                    f"sys.exit({exit_code})"
                )
                with patch.dict("os.environ", {"GITHUB_OUTPUT": str(outputs)}), patch("sys.stderr", io.StringIO()):
                    with self.assertRaises(ar.AnalysisError) as caught:
                        ar._run_command([sys.executable, "-c", program], Path(tmp) / "out")
                self.assertEqual(str(caught.exception), message)
                self.assertEqual(outputs.read_text(), f"failure_reason={message}\n")

    def test_a_refused_call_is_not_taken_for_a_rejected_key(self) -> None:
        # argparse exits 2 too: an older Core than the pin refuses --depth-cap.
        with tempfile.TemporaryDirectory() as tmp:
            outputs = Path(tmp) / "github_output"
            program = "import sys; print('codeboarding: error: unrecognized arguments: --depth-cap 2', file=sys.stderr); sys.exit(2)"
            with patch.dict("os.environ", {"GITHUB_OUTPUT": str(outputs)}), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(ar.AnalysisError) as caught:
                    ar._run_command([sys.executable, "-c", program], Path(tmp) / "out")

            message = "The CodeBoarding CLI refused the call (exit code 2): codeboarding: error: unrecognized arguments: --depth-cap 2"
            self.assertEqual(str(caught.exception), message)
            self.assertEqual(outputs.read_text(), f"failure_reason={message}\n")

    def test_a_refusal_in_the_payload_says_what_core_said(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outputs = Path(tmp) / "github_output"
            payload = json.dumps(
                {"mode": "incremental", "error": "OPENAI_API_KEY is not set", "kind": "api_key_missing"}
            )
            with (
                patch.dict("os.environ", {"GITHUB_OUTPUT": str(outputs)}),
                self.assertRaises(ar.AnalysisError) as caught,
            ):
                ar._parse_cli_response(payload, tmp)

            message = "CodeBoarding could not analyze (api_key_missing): OPENAI_API_KEY is not set"
            self.assertEqual(str(caught.exception), message)
            self.assertEqual(outputs.read_text(), f"failure_reason={message}\n")

    def test_run_command_leaves_other_failures_unnamed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outputs = Path(tmp) / "github_output"

            error = self._fail_with(1, outputs)

            self.assertIn("exit code 1", str(error))
            self.assertFalse(outputs.exists())

    def test_incremental_passes_the_depth_and_reports_how_core_reused_the_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            out_dir = root / "out"
            checkout.mkdir()
            out_dir.mkdir()
            analysis_path = out_dir / "analysis.json"
            analysis_path.write_text("ok", encoding="utf-8")
            seed = out_dir / "static_analysis.pkl"
            seed.write_text("seed", encoding="utf-8")

            def fake_run(args, _output_dir):
                self.assertEqual(args[1], "incremental")
                self.assertEqual(args[args.index("--depth-cap") + 1], "3")
                self.assertNotIn("--force", args)
                return json.dumps(
                    {
                        "analysis_path": str(analysis_path.relative_to(out_dir.parent)),
                        "requiresFullAnalysis": False,
                        "mode": "full",
                        "reuse": "regrouped",
                    }
                )

            stdout = io.StringIO()
            with patch("sys.stdout", stdout), patch.object(ar, "_run_command", side_effect=fake_run):
                ar.main(["incremental", "--checkout", str(checkout), "--output-dir", str(out_dir), "--depth-cap", "3"])
            lines = dict(line.split("=", 1) for line in stdout.getvalue().splitlines() if "=" in line)
            # analysis_mode stays the public full/incremental; reuse is the detail the action branches on.
            self.assertEqual(
                lines, {"analysis_mode": "full", "reuse": "regrouped", "analysis_path": str(analysis_path)}
            )
            self.assertTrue(seed.exists(), "an incremental run continues from what the directory holds")

    def test_an_unknown_mode_breaks_the_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            (Path(tmp) / "repo").mkdir()
            out_dir.mkdir()
            (out_dir / "analysis.json").write_text("ok", encoding="utf-8")
            response = json.dumps(
                {"analysis_path": "out/analysis.json", "requiresFullAnalysis": False, "mode": "depth"}
            )
            with patch("sys.stdout", io.StringIO()), patch.object(ar, "_run_command", return_value=response):
                with self.assertRaisesRegex(ar.AnalysisError, "'mode'"):
                    ar.main(
                        [
                            "incremental",
                            "--checkout",
                            str(Path(tmp) / "repo"),
                            "--output-dir",
                            str(out_dir),
                            "--depth-cap",
                            "2",
                        ]
                    )

    def test_every_mode_needs_a_depth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            checkout.mkdir()
            for mode in ("incremental", "full"):
                with self.subTest(mode=mode), patch("sys.stderr", io.StringIO()):
                    with self.assertRaises(SystemExit):
                        ar.main([mode, "--checkout", str(checkout), "--output-dir", str(root / "out")])

    def test_main_full_uses_generated_analysis_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            out_dir = root / "out"
            checkout.mkdir()
            out_dir.mkdir()
            # fresh_analysis: the action cleared the directory and copied the user's configuration in.
            config = out_dir / ".codeboardingignore"
            config.write_text("build/\n", encoding="utf-8")

            def fake_run(_args, output_dir):
                self.assertIn("--depth-cap", _args)
                self.assertIn("--force", _args)
                self.assertNotIn("--depth-level", _args)
                (output_dir / "analysis.json").write_text("ok", encoding="utf-8")
                return "human-readable CLI output"

            stdout = io.StringIO()
            with patch("sys.stdout", stdout), patch.object(ar, "_run_command", side_effect=fake_run):
                ar.main(
                    [
                        "full",
                        "--checkout",
                        str(checkout),
                        "--output-dir",
                        str(out_dir),
                        "--depth-cap",
                        "1",
                    ]
                )

            self.assertIn(f"analysis_path={out_dir / 'analysis.json'}", stdout.getvalue())
            self.assertIn("analysis_mode=full\nreuse=full\n", stdout.getvalue())
            self.assertTrue(config.exists(), "--force is Core's to honour; the configuration stays")

    def test_old_depth_input_is_rejected(self) -> None:
        with patch("sys.stderr", io.StringIO()), patch.object(ar, "_run_command") as command:
            with self.assertRaises(SystemExit) as raised:
                ar.main(["full", "--checkout", ".", "--output-dir", ".", "--depth-level", "3"])
        self.assertEqual(raised.exception.code, 2)
        command.assert_not_called()

    def test_main_rejects_bad_cli_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            out_dir = root / "out"
            checkout.mkdir()
            out_dir.mkdir()
            with self.assertRaises(ar.AnalysisError):
                with patch.object(ar, "_run_command", return_value="not-json"):
                    ar.main(
                        [
                            "incremental",
                            "--checkout",
                            str(checkout),
                            "--output-dir",
                            str(out_dir),
                            "--depth-cap",
                            "2",
                        ]
                    )


if __name__ == "__main__":
    unittest.main()
