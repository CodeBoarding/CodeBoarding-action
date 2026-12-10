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
import zlib
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import oidc_relay

# The proxy's Function URL base64-encodes a binary body and caps the encoded request at
# 6 MB, so 4 MB raw is what fits.
MAX_BYTES = 4 * 1024 * 1024
TRUNCATED = b"[CodeBoarding: the beginning of this log was dropped to fit the 4 MB upload]\n"
# Core rotates a log at 10 MB into <name>.log.1 to <name>.log.5, the highest number the oldest.
ROTATED = re.compile(r"\.log\.(\d+)$")


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6) as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def bundle(directory: Path) -> bytes:
    """The directory as a .tar.gz of at most MAX_BYTES.

    Over the cap, Core's rotated backups are left out first, oldest first, for as long as
    the rest is still over. Then every remaining Core log keeps the same length of its
    end, the longest that fits: a failure is at the end of a log, and the newest log is
    one of these. failure.json and relay.log are never cut.
    """
    files, unreadable = {}, []
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            name = path.relative_to(directory).as_posix()
            try:
                files[name] = path.read_bytes()
            except OSError:
                unreadable.append(name)
    if unreadable:
        print(f"::warning::Left out of the shared diagnostics, as they could not be read: {', '.join(unreadable)}")
    # A file's own compressed size is about what it adds to the archive: one pass says how
    # many backups to leave out without packing the archive once per backup. The margin
    # covers tar headers.
    sizes = {name: len(zlib.compress(content, 6)) for name, content in files.items()}
    over = sum(sizes.values()) + 64 * 1024 - MAX_BYTES
    backups = sorted((name for name in files if ROTATED.search(name)), key=lambda name: -int(ROTATED.search(name)[1]))
    for name in backups:
        if over <= 0:
            break
        over -= sizes[name]
        del files[name]
    data = _tar(files)
    if len(data) <= MAX_BYTES:
        return data

    logs = {name: content for name, content in files.items() if name.startswith("engine-logs/")}
    best, low, high = b"", 0, max((len(content) for content in logs.values()), default=0)
    while True:
        cap = (low + high) // 2
        data = _tar(
            {
                **files,
                **{
                    name: TRUNCATED + content[len(content) - cap :]
                    for name, content in logs.items()
                    if len(content) > cap
                },
            }
        )
        if len(data) <= MAX_BYTES:
            best, low = data, cap
        else:
            high = cap
        # Within 1/64 of the longest tail that fits, or nothing left to cut.
        if high - low <= max(high // 64, 1):
            break
    if not best:
        raise ValueError("failure.json and relay.log alone do not fit in 4 MB")
    return best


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
    request_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    request_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not request_url or not request_token:
        print(
            "::warning::Could not share the diagnostics with CodeBoarding: sharing needs "
            "`permissions: id-token: write` on this job, and GitHub gave it no OIDC token."
        )
        return 0
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as scratch:
        license_file = None
        if os.environ.get("LICENSE_KEY", "").strip():
            license_file = Path(scratch) / "license.txt"
            license_file.write_text(os.environ["LICENSE_KEY"].strip(), encoding="utf-8")
        config = oidc_relay.RelayConfig(proxy_url, request_url, request_token, license_file)
        try:
            shared_id = share(Path(os.environ["DIAGNOSTICS_DIR"]), os.environ["RUN_ID"], config)
        except HTTPError as error:
            try:
                with error:
                    body = json.dumps(oidc_relay._logged_body(error.read()))
            except (OSError, HTTPException) as unread:
                body = f"(the answer could not be read: {unread})"
            print(f"::warning::Could not share the diagnostics with CodeBoarding: HTTP {error.code} {body}")
            return 0
        except (RuntimeError, URLError, OSError, HTTPException, ValueError, KeyError, TypeError) as error:
            print(f"::warning::Could not share the diagnostics with CodeBoarding: {error}")
            return 0
    print(f"Shared the diagnostics with CodeBoarding as {shared_id}.")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as outputs:
        outputs.write(f"id={shared_id}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
