#!/usr/bin/env python3
"""Stops a run whose LLM can no longer be called, before any analysis starts.

A spent quota otherwise shows at the first model call, after the static analysis.
Only a definite "spent" stops the run: a check that cannot reach a verdict leaves the
analysis to try, as every run did before this existed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DOCS = "https://github.com/CodeBoarding/CodeBoarding-action#authentication-and-providers"
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"

HOSTED_SPENT = (
    "This account's free CodeBoarding quota is used up for the week, so no analysis ran; it resets weekly. "
    f"Wait for the reset, or switch to `llm: license` or your own provider key ([how]({DOCS}))."
)
KEY_SPENT = (
    "The key in `openrouter_api_key` has reached its OpenRouter spending limit, so no analysis ran. "
    "Raise the key's limit on openrouter.ai, or use another key."
)


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    try:
        with urlopen(Request(url, headers=headers or {}), timeout=30) as response:  # nosec B310 - fixed URLs
            return response.status, response.read()
    except HTTPError as response:
        return response.code, response.read()


def verdict(auth_dir: Path) -> str | None:
    """The reason the run cannot call its LLM, or None when it can or that is unknown."""
    tier = (auth_dir / "tier").read_text(encoding="utf-8").strip()
    env = auth_dir / "env"
    if tier in ("hosted", "license"):
        # Through the relay, which signs the request as this run. The proxy checks the
        # quota on every request before forwarding it; one without a body runs no model
        # and is not metered, so asking costs nothing. Paid licences always pass.
        status, _ = _get((env / "OPENROUTER_BASE_URL").read_text(encoding="utf-8").rstrip("/") + "/models")
        if status == 402:
            return HOSTED_SPENT
        if status != 200:
            print(f"::notice::Could not check the CodeBoarding quota (HTTP {status}); analyzing anyway.")
        return None
    if (auth_dir / "provider-name").read_text(encoding="utf-8").strip() != "openrouter":
        return None
    key = (env / "OPENROUTER_API_KEY").read_text(encoding="utf-8").strip()
    status, body = _get(OPENROUTER_KEY_URL, {"Authorization": f"Bearer {key}"})
    if status != 200:
        print(f"::notice::Could not check the OpenRouter key's limit (HTTP {status}); analyzing anyway.")
        return None
    # null means the key has no limit.
    remaining = json.loads(body).get("data", {}).get("limit_remaining")
    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) and remaining <= 0:
        return KEY_SPENT
    return None


def main() -> int:
    try:
        reason = verdict(Path(os.environ["RUNNER_TEMP"]) / "codeboarding-auth")
    except Exception as exc:  # best effort: never the reason a run fails
        print(f"::notice::Could not check the LLM quota ({type(exc).__name__}); analyzing anyway.")
        return 0
    if reason is None:
        return 0
    print(f"::error title=CodeBoarding LLM quota::{reason}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"failure_reason={reason}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
