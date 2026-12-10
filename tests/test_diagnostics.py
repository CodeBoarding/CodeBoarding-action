"""A failed run hands CodeBoarding what it needs to explain it: logs, never credentials or analysis output."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts" / "action"
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")
SHARE = ROOT / "scripts" / "share_diagnostics.py"
sys.path.insert(0, str(ROOT / "scripts"))
import share_diagnostics  # noqa: E402


def _steps() -> dict[str, str]:
    runs = ACTION[ACTION.index("\nruns:\n") :]
    return {step.splitlines()[0]: step for step in re.split(r"\n    - name: ", runs)[1:]}


class CollectDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.runner_temp = Path(temp_dir.name)
        self.outputs = self.runner_temp / "outputs"
        self.env = {
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(self.runner_temp),
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_JOB": "review",
            "GITHUB_OUTPUT": str(self.outputs),
            "ACTION_PATH": str(ROOT),
        }

    def _write(self, relative: str, text: str) -> None:
        path = self.runner_temp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _run(self, script: str, **extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(SCRIPTS / script)], env={**self.env, **extra}, capture_output=True, text=True, check=False
        )

    def test_clearing_credentials_keeps_the_relay_log(self) -> None:
        self._write("codeboarding-auth/relay.log", "relay: POST /chat/completions -> 400\n")
        self._write("codeboarding-auth/license.txt", "license-secret")
        self.assertEqual(self._run("clear-auth.sh").returncode, 0)
        self.assertFalse((self.runner_temp / "codeboarding-auth").exists())
        self.assertEqual(
            (self.runner_temp / "codeboarding-diagnostics" / "relay.log").read_text(encoding="utf-8"),
            "relay: POST /chat/completions -> 400\n",
        )

    def test_the_bundle_holds_logs_and_a_summary_only(self) -> None:
        self._write("codeboarding-auth/relay.log", "relay: POST /chat/completions -> 400 run_id=gh-42-2-head\n")
        self._write("codeboarding-auth/env/OPENROUTER_API_KEY", "provider-secret")
        self.assertEqual(self._run("clear-auth.sh").returncode, 0)
        self._write("codeboarding-review/head-state/logs/20261210.log", "engine log line\n")
        self._write("codeboarding-review/head-state/analysis.json", "{}")
        self._write("codeboarding-sync/analysis/logs/20261210.log.1", "rotated\n")
        # The customer's own checkouts, beside the state directories, can hold logs/ too.
        self._write("codeboarding-review/base/src/logs/settings.py", "customer code\n")
        self._write("codeboarding-preview/tree-1/app/logs/handler.py", "customer code\n")
        self._write(
            "codeboarding-states",
            "".join(
                f"{self.runner_temp / state}\n"
                for state in (
                    "codeboarding-review/base-state",
                    "codeboarding-review/head-state",
                    "codeboarding-sync/analysis",
                    "codeboarding-review/head-state",
                )
            ),
        )
        steps = {
            "review_analyze": {"outcome": "failure", "outputs": {"failure_reason": "x"}},
            "llm": {"outcome": "success"},
        }

        result = self._run(
            "collect-diagnostics.sh",
            STEPS=json.dumps(steps),
            MODE="review",
            FAILURE_REASON="Core failed.",
            LLM_TIER="hosted",
            JOB_STATUS="success",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        bundle = self.runner_temp / "codeboarding-diagnostics"
        files = sorted(str(p.relative_to(bundle)) for p in bundle.rglob("*") if p.is_file())
        self.assertEqual(
            files,
            [
                "engine-logs/codeboarding-review/head-state/logs/20261210.log",
                "engine-logs/codeboarding-sync/analysis/logs/20261210.log.1",
                "failure.json",
                "relay.log",
            ],
        )
        failure = json.loads((bundle / "failure.json").read_text(encoding="utf-8"))
        self.assertEqual(failure["run_id"], "gh-42-2")
        # A failure inside this composite action is not the job's status yet.
        self.assertEqual(failure["status"], "failure")
        self.assertEqual(failure["failed_steps"], ["review_analyze"])
        self.assertEqual(failure["cancelled_steps"], [])
        self.assertEqual(failure["failure_reason"], "Core failed.")
        self.assertEqual(failure["llm_tier"], "hosted")
        self.assertTrue(failure["action_version"])
        self.assertNotIn("outputs", json.dumps(failure))

        self.assertIn("::group::CodeBoarding relay log\nrelay: POST /chat/completions -> 400", result.stdout)
        outputs = self.outputs.read_text(encoding="utf-8")
        self.assertIn(f"dir={bundle}\n", outputs)
        self.assertIn("name=codeboarding-diagnostics-42-2-review\n", outputs)
        self.assertIn("run_id=gh-42-2\n", outputs)

    def test_a_run_without_engine_logs_or_relay_still_gets_a_summary(self) -> None:
        result = self._run("collect-diagnostics.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("relay log", result.stdout)
        self.assertTrue((self.runner_temp / "codeboarding-diagnostics" / "failure.json").is_file())

    def test_a_cancelled_run_says_so(self) -> None:
        # The job's timeout-minutes cancels it; the step running then ends cancelled.
        steps = {"review_analyze": {"outcome": "cancelled"}, "llm": {"outcome": "success"}}
        result = self._run("collect-diagnostics.sh", STEPS=json.dumps(steps), JOB_STATUS="cancelled")
        self.assertEqual(result.returncode, 0, result.stderr)
        failure = json.loads((self.runner_temp / "codeboarding-diagnostics" / "failure.json").read_text())
        self.assertEqual(failure["status"], "cancelled")
        self.assertEqual(failure["failed_steps"], [])
        self.assertEqual(failure["cancelled_steps"], ["review_analyze"])


class DiagnosticsWiringTests(unittest.TestCase):
    def test_diagnostics_are_collected_after_the_relay_stops_in_both_modes(self) -> None:
        steps = _steps()
        names = list(steps)
        self.assertNotIn("mode ==", steps["Remove analysis credentials"].split("\n")[1])
        self.assertLess(names.index("Remove analysis credentials"), names.index("Collect diagnostics"))
        self.assertLess(names.index("Collect diagnostics"), names.index("Upload diagnostics"))
        upload = steps["Upload diagnostics"]
        self.assertIn("continue-on-error: true", upload)
        self.assertIn("path: ${{ steps.diagnostics.outputs.dir }}", upload)

    def test_the_diagnostics_chain_runs_on_failure_and_on_cancellation(self) -> None:
        # Diagnostics exist only once a step has failed or the job was cancelled (its timeout-minutes).
        # An `if:` without a status function gets an implicit success(), false by then, and a
        # failure()-only one skips a timed-out run.
        steps = _steps()
        names = list(steps)
        chain = [
            name
            for name in names[names.index("Collect diagnostics") :]
            if name == "Collect diagnostics" or re.search(r"\n      if: .*steps\.\w*diagnostics\.", steps[name])
        ]
        # Except sharing, which a cancellation must not spend the weekly upload limit on.
        chain.remove("Share diagnostics with CodeBoarding")
        self.assertIn("\n      if: failure() && ", steps["Share diagnostics with CodeBoarding"])
        self.assertNotIn("cancelled()", steps["Share diagnostics with CodeBoarding"])
        self.assertIn("Upload diagnostics", chain)
        self.assertIn("Point the job summary at the diagnostics", chain)
        for name in chain:
            with self.subTest(step=name):
                self.assertIn("\n      if: (failure() || cancelled()) && ", steps[name])

    def test_the_failure_comment_names_the_run_and_the_artifact(self) -> None:
        comment = _steps()["Post review failure"]
        self.assertIn("gh-${{ github.run_id }}-${{ github.run_attempt }}", comment)
        self.assertIn("steps.diagnostics.outputs.name", comment)
        self.assertLess(list(_steps()).index("Upload diagnostics"), list(_steps()).index("Post review failure"))


# The shape licensing-aws gives it: diagnostics/<repository>/<run id>/<UTC time>.tar.gz.
SHARED_ID = "diagnostics/acme/widgets/gh-42-2/20261210T120000.123456Z.tar.gz"


class _Proxy(BaseHTTPRequestHandler):
    """Answers the OIDC token request and the diagnostics upload, as GitHub and the proxy do."""

    status = 201
    received: list[tuple[object, bytes]] = []

    def do_GET(self):
        self._answer(200, b'{"value": "jwt-1"}')

    def do_POST(self):
        self.received.append((self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
        if self.status == 502:
            # An error answer cut short.
            self.send_response(502)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"error"')
            self.close_connection = True
            return
        self._answer(
            self.status,
            (
                json.dumps({"id": SHARED_ID})
                if self.status == 201
                else json.dumps(
                    {"error": {"message": "The bundle is too large.", "type": "gha_proxy", "code": "bundle_too_large"}}
                )
            ).encode(),
        )

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class ShareDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.bundle_dir = self.root / "codeboarding-diagnostics"
        (self.bundle_dir / "engine-logs").mkdir(parents=True)
        (self.bundle_dir / "relay.log").write_text("relay: POST /chat/completions -> 400\n", encoding="utf-8")
        (self.bundle_dir / "failure.json").write_text('{"run_id": "gh-42-2"}', encoding="utf-8")
        _Proxy.status, _Proxy.received = 201, []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def _run(self, **extra: str) -> subprocess.CompletedProcess:
        env = {
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(self.root),
            "GITHUB_OUTPUT": str(self.root / "outputs"),
            "DIAGNOSTICS_DIR": str(self.bundle_dir),
            "RUN_ID": "gh-42-2",
            "PROXY_URL": self.url,
            "ACTIONS_ID_TOKEN_REQUEST_URL": f"{self.url}/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
            **extra,
        }
        return subprocess.run([sys.executable, str(SHARE)], env=env, capture_output=True, text=True, check=False)

    def test_the_bundle_is_sent_like_an_llm_call_and_its_id_reported(self) -> None:
        result = self._run(LICENSE_KEY=" a-license ")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"Shared the diagnostics with CodeBoarding as {SHARED_ID}.", result.stdout)
        self.assertIn(f"id={SHARED_ID}\n", (self.root / "outputs").read_text(encoding="utf-8"))

        [(headers, body)] = _Proxy.received
        self.assertEqual(headers["Authorization"], "Bearer jwt-1~codeboarding-license~a-license")
        self.assertEqual(headers["Content-Type"], "application/gzip")
        self.assertEqual(headers["X-CodeBoarding-Run-Id"], "gh-42-2")
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            self.assertEqual(sorted(tar.getnames()), ["failure.json", "relay.log"])
        self.assertEqual(list(self.root.glob("tmp*")), [], "the license copy is left behind")

    def test_a_refused_upload_never_fails_the_run(self) -> None:
        _Proxy.status = 413
        result = self._run()
        self.assertEqual(result.returncode, 0)
        self.assertIn(
            '::warning::Could not share the diagnostics with CodeBoarding: HTTP 413 {"message": "The bundle is too'
            ' large.", "type": "gha_proxy", "code": "bundle_too_large"}',
            result.stdout,
        )
        self.assertFalse((self.root / "outputs").exists())

    def test_an_error_answer_cut_short_is_still_a_warning(self) -> None:
        _Proxy.status = 502
        result = self._run()
        self.assertEqual(result.returncode, 0)
        self.assertIn(
            "::warning::Could not share the diagnostics with CodeBoarding: HTTP 502 (the answer", result.stdout
        )
        self.assertNotIn("Traceback", result.stderr)

    def test_an_unreadable_file_is_left_out_and_named(self) -> None:
        unreadable = self.bundle_dir / "engine-logs" / "locked.log"
        unreadable.write_text("x", encoding="utf-8")
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o600)
        if os.access(unreadable, os.R_OK):
            self.skipTest("running as a user who can read anything")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "::warning::Left out of the shared diagnostics, as they could not be read: engine-logs/locked.log",
            result.stdout,
        )
        [(_, body)] = _Proxy.received
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            self.assertEqual(sorted(tar.getnames()), ["failure.json", "relay.log"])

    def test_a_run_on_its_own_provider_key_sends_nothing(self) -> None:
        result = self._run(PROXY_URL="")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::notice::", result.stdout)
        self.assertEqual(_Proxy.received, [])

    def test_a_job_without_id_token_permission_is_told_so(self) -> None:
        result = self._run(ACTIONS_ID_TOKEN_REQUEST_URL="", ACTIONS_ID_TOKEN_REQUEST_TOKEN="")
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning::", result.stdout)
        self.assertIn("`permissions: id-token: write`", result.stdout)
        self.assertEqual(_Proxy.received, [])

    def test_an_oversized_bundle_drops_old_backups_then_keeps_every_logs_end(self) -> None:
        # Core rotates at 10 MB and keeps 5 backups; base and head make 12 such files. Random
        # bytes do not compress, so 120 MB of them is 30 times the cap.
        started = time.monotonic()
        for role in ("base", "head"):
            logs = self.bundle_dir / "engine-logs" / f"{role}-state" / "logs"
            logs.mkdir(parents=True)
            for n in range(6):
                name = "20261210_120000.log" + (f".{n}" if n else "")
                (logs / name).write_bytes(os.urandom(10 * 1024 * 1024) + f"\n{role} log {n} ends\n".encode())
        data = share_diagnostics.bundle(self.bundle_dir)
        self.assertLess(time.monotonic() - started, 30)
        self.assertLessEqual(len(data), share_diagnostics.MAX_BYTES)

        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            kept = {name: tar.extractfile(name).read() for name in tar.getnames()}
        self.assertEqual(kept.pop("relay.log"), b"relay: POST /chat/completions -> 400\n")
        self.assertEqual(kept.pop("failure.json"), b'{"run_id": "gh-42-2"}')
        # Every backup went before the newest logs were cut, and those keep equal ends.
        self.assertEqual(
            sorted(kept),
            ["engine-logs/base-state/logs/20261210_120000.log", "engine-logs/head-state/logs/20261210_120000.log"],
        )
        for role in ("base", "head"):
            log = kept[f"engine-logs/{role}-state/logs/20261210_120000.log"]
            self.assertTrue(log.startswith(share_diagnostics.TRUNCATED))
            self.assertTrue(log.endswith(f"\n{role} log 0 ends\n".encode()))
            self.assertGreater(len(log), 1024 * 1024)
        self.assertEqual(len(set(map(len, kept.values()))), 1)

    def test_only_as_many_backups_as_needed_are_dropped_oldest_first(self) -> None:
        logs = self.bundle_dir / "engine-logs" / "head-state" / "logs"
        logs.mkdir(parents=True)
        for n in range(4):
            name = "run.log" + (f".{n}" if n else "")
            (logs / name).write_bytes(os.urandom(1536 * 1024))
        with tarfile.open(fileobj=io.BytesIO(share_diagnostics.bundle(self.bundle_dir)), mode="r:gz") as tar:
            names = sorted(tar.getnames())
            sizes = {name: tar.getmember(name).size for name in names}
        self.assertEqual(
            names,
            [
                "engine-logs/head-state/logs/run.log",
                "engine-logs/head-state/logs/run.log.1",
                "failure.json",
                "relay.log",
            ],
        )
        self.assertEqual(sizes["engine-logs/head-state/logs/run.log"], 1536 * 1024, "a log was cut")


class ShareDiagnosticsInputTests(unittest.TestCase):
    def test_sharing_is_opt_in_and_can_never_fail_the_run(self) -> None:
        section = ACTION[ACTION.index("\ninputs:\n") : ACTION.index("\noutputs:\n")]
        declaration = section[section.index("  share_diagnostics:\n") :].split("\n  github_token:")[0]
        self.assertIn("default: 'false'", declaration)
        share = _steps()["Share diagnostics with CodeBoarding"]
        self.assertIn("inputs.share_diagnostics == 'true'", share)
        self.assertIn("continue-on-error: true", share)
        # Only a run that started the relay has a proxy to send to.
        self.assertIn("PROXY_URL: ${{ steps.auth.outputs.proxy_url }}", share)
        self.assertIn('echo "proxy_url=$HOSTED_PROXY_URL"', (SCRIPTS / "configure-auth.sh").read_text(encoding="utf-8"))
        names = list(_steps())
        self.assertLess(names.index("Collect diagnostics"), names.index("Share diagnostics with CodeBoarding"))
        self.assertLess(names.index("Share diagnostics with CodeBoarding"), names.index("Post review failure"))
        self.assertIn("steps.share_diagnostics.outputs.id", _steps()["Post review failure"])
        self.assertIn("`share_diagnostics`", (ROOT / "README.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
