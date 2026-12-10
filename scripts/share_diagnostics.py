#!/usr/bin/env python3
"""Sends a failed run's diagnostics bundle to CodeBoarding, for workflows that opt in.

The bundle is the directory collect-diagnostics.sh fills (Core's logs, the relay's log,
failure.json), packed as a .tar.gz of at most 4 MB. It authenticates exactly as the
relay does for LLM calls, with the same code, so only a run on CodeBoarding's hosted
credentials can send one. Never fails: sharing is a courtesy, not part of the run.

Prints the id CodeBoarding stored it under and writes it to the step's outputs as id=.
"""

from __future__ import annotations

import io
import json
import os
import re
import tarfile
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import oidc_relay

# The proxy's Function URL base64-encodes a binary body and caps the encoded request at
# 6 MB, so 4 MB raw is what fits.
MAX_BYTES = 4 * 1024 * 1024
TRUNCATED = b"[CodeBoarding: the beginning of this log was dropped to fit the 4 MB upload]\n"


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def bundle(directory: Path) -> bytes:
    """The directory as a .tar.gz of at most MAX_BYTES.

    Over the cap, the largest file loses its beginning, never its end: a failure is
    at the end of a log. Compressed size shrinks about in proportion, with a margin.
    """
    files = {p.relative_to(directory).as_posix(): p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file()}
    for _ in range(20):
        data = _tar(files)
        if len(data) <= MAX_BYTES:
            return data
        largest = max(files, key=lambda name: len(files[name]))
        keep = int(len(files[largest]) * MAX_BYTES / len(data) * 0.9)
        files[largest] = TRUNCATED + files[largest][-keep:]
    raise ValueError("the diagnostics do not fit in 4 MB")


def share(directory: Path, run_id: str, config: oidc_relay.RelayConfig) -> str:
    request = Request(
        oidc_relay._upstream_url(config.upstream_base_url, "/codeboarding/diagnostics"),
        data=bundle(directory),
        headers={
            "Authorization": oidc_relay._authorization(config),
            "Content-Type": "application/gzip",
            "X-CodeBoarding-Run-Id": run_id,
        },
        method="POST",
    )
    with urlopen(request, timeout=60) as response:  # nosec B310 - CodeBoarding's proxy URL
        shared_id = json.loads(response.read())["id"]
    # It goes into the step's outputs and a comment: one plain token, or nothing.
    if not isinstance(shared_id, str) or not re.fullmatch(r"[\w./:-]+", shared_id):
        raise ValueError(f"unexpected id in the answer: {shared_id!r}")
    return shared_id


def main() -> int:
    proxy_url = os.environ.get("PROXY_URL", "")
    if not proxy_url:
        print(
            "::notice::share_diagnostics sends the diagnostics with CodeBoarding's hosted credentials, "
            "which this run never set up (llm names a provider, or the run failed before). "
            "Download the diagnostics artifact instead."
        )
        return 0
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as scratch:
        license_file = None
        if os.environ.get("LICENSE_KEY", "").strip():
            license_file = Path(scratch) / "license.txt"
            license_file.write_text(os.environ["LICENSE_KEY"].strip(), encoding="utf-8")
        config = oidc_relay.RelayConfig(
            proxy_url,
            os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", ""),
            os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", ""),
            license_file,
        )
        try:
            shared_id = share(Path(os.environ["DIAGNOSTICS_DIR"]), os.environ["RUN_ID"], config)
        except HTTPError as error:
            with error:
                body = error.read()[:300].decode("utf-8", "replace")
            print(f"::warning::Could not share the diagnostics with CodeBoarding: HTTP {error.code} {body}")
            return 0
        except (RuntimeError, URLError, OSError, ValueError, KeyError, TypeError) as error:
            print(f"::warning::Could not share the diagnostics with CodeBoarding: {error}")
            return 0
    print(f"Shared the diagnostics with CodeBoarding as {shared_id}.")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as outputs:
        outputs.write(f"id={shared_id}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
