#!/usr/bin/env python3
"""Execute CodeBoarding CLI commands and validate their JSON contract."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Thread

PROG = "codeboarding"
# Shared with CodeBoarding/codeboarding_cli/main.py; keep the prefix in sync.
ENGINE_ERROR_PREFIX = "CodeBoarding: "

QUOTA_EXHAUSTED = "The LLM provider's token or credit quota is exhausted. Add credits or raise the quota, then re-run."


class AnalysisError(RuntimeError):
    pass


def _refused(reason: str) -> AnalysisError:
    """Names why Core refused the run in the step's outputs, which the review comment and sync summary show."""
    # Written straight to the outputs: the shell never sees this script's stdout on failure.
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as outputs:
        outputs.write(f"failure_reason={reason}\n")
    return AnalysisError(reason)


def _parse_cli_response(raw: str, working_dir: str) -> tuple[Path, dict]:
    if not raw.strip():
        raise AnalysisError("CodeBoarding command produced no JSON output")

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        payload = None
        lines = raw.splitlines()
        for index, line in enumerate(lines):
            if line.lstrip().startswith("{"):
                try:
                    payload = json.loads("\n".join(lines[index:]))
                except json.JSONDecodeError:
                    continue
        if payload is None:
            raise AnalysisError(f"Invalid CodeBoarding JSON response: {exc}") from exc

    if not isinstance(payload, dict):
        raise AnalysisError("CodeBoarding JSON response is not an object")
    # Core reports some refusals, such as a missing API key, in the payload of a successful exit.
    if payload.get("error"):
        raise _refused(f"CodeBoarding could not analyze ({payload.get('kind') or 'error'}): {payload['error']}")
    # With --depth-cap Core settles every difference itself, so asking for a full run breaks the contract.
    if payload.get("requiresFullAnalysis") not in (False, "false"):
        raise AnalysisError(f"Invalid contract field 'requiresFullAnalysis': {payload.get('requiresFullAnalysis')!r}")

    path = payload.get("analysis_path")
    if not isinstance(path, str) or not path.strip():
        raise AnalysisError("Missing or empty 'analysis_path' in CLI response")
    analysis_path = Path(path)
    if not analysis_path.is_absolute():
        analysis_path = Path(working_dir) / analysis_path
    if not analysis_path.is_file():
        raise AnalysisError(f"analysis_path points to a non-file: {analysis_path}")

    return analysis_path, payload


def _run_command(args: list[str], output_dir: Path) -> str:
    process = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        cwd=str(output_dir.parent),
    )
    stderr_lines: list[str] = []

    def forward_stderr() -> None:
        for line in process.stderr or ():
            stderr_lines.append(line)
            print(line, end="", file=sys.stderr, flush=True)

    # Drain both pipes while the engine runs, preserving stdout's JSON contract.
    stderr_reader = Thread(target=forward_stderr)
    stderr_reader.start()
    stdout_lines: list[str] = []
    for line in process.stdout or ():
        stdout_lines.append(line)
        # The shell captures this helper's stdout as its result contract. Mirror
        # CLI stdout to stderr so engine progress remains visible in Actions.
        print(line, end="", file=sys.stderr, flush=True)

    if process.stdout is not None:
        process.stdout.close()
    return_code = process.wait()
    stderr_reader.join()
    if process.stderr is not None:
        process.stderr.close()
    stdout = "".join(stdout_lines)
    if return_code != 0:
        if return_code in (2, 3):
            # Exit 2 is Core refusing a key, and also argparse refusing the call (as an older Core does
            # --depth-cap). Only Core prints its reason after the prefix, so that wins; without it, the
            # last stderr line is the best message we have.
            reasons = [
                line.split(ENGINE_ERROR_PREFIX, 1)[1].strip() for line in stderr_lines if ENGINE_ERROR_PREFIX in line
            ]
            last = next((line.strip() for line in reversed(stderr_lines) if line.strip()), "no message")
            fallback = (
                QUOTA_EXHAUSTED if return_code == 3 else f"The CodeBoarding CLI refused the call (exit code 2): {last}"
            )
            raise _refused((reasons[-1] if reasons else "") or fallback)
        details = stdout.strip() or f"exit code {return_code}; see command logs above"
        raise AnalysisError(f"Command failed ({' '.join(args)}): {details}")

    return stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=["incremental", "full"],
        help="incremental continues from whatever the output directory holds; full starts from nothing",
    )
    parser.add_argument("--checkout", required=True, help="Path to repository checkout")
    parser.add_argument("--output-dir", required=True, help="Action-owned output directory")
    parser.add_argument("--depth-cap", required=True, help="Maximum hierarchy depth")

    args = parser.parse_args(argv)
    checkout = Path(args.checkout)
    output_dir = Path(args.output_dir)
    if not checkout.is_dir():
        raise SystemExit(f"Missing checkout directory: {checkout}")

    output_dir.mkdir(parents=True, exist_ok=True)
    command = [
        PROG,
        args.mode,
        "--local",
        str(checkout),
        "--output-dir",
        str(output_dir),
        "--depth-cap",
        args.depth_cap,
    ]
    if args.mode == "full":
        command.append("--force")
    stdout = _run_command(command, output_dir)
    if args.mode == "incremental":
        analysis_path, payload = _parse_cli_response(stdout, str(output_dir.parent))
        mode = payload.get("mode", "incremental")
        if mode not in ("full", "incremental"):
            raise AnalysisError(f"Invalid contract field 'mode': {mode!r}")
        # How much of the directory Core reused, finer than the mode: unchanged, resaved, depth...
        reuse = payload.get("reuse") or mode
    else:
        analysis_path, mode, reuse = output_dir / "analysis.json", "full", "full"
        if not analysis_path.is_file():
            raise AnalysisError(f"Full analysis did not produce: {analysis_path}")
    # The step's outputs, not a log: the callers append stdout to $GITHUB_OUTPUT.
    print(f"analysis_mode={mode}")
    print(f"reuse={reuse}")
    print(f"analysis_path={analysis_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AnalysisError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        raise SystemExit(1)
