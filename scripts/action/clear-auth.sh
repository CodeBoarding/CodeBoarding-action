#!/usr/bin/env bash
# Stops the credential relay and deletes the resolved credentials. with-auth.sh
# calls it after its command; the action also runs it once at the end, so a step
# that kept credentials for the next one never leaves them behind.
AUTH_DIR="${RUNNER_TEMP}/codeboarding-auth"
if [ -s "$AUTH_DIR/relay.pid" ]; then
  kill "$(cat "$AUTH_DIR/relay.pid")" 2>/dev/null || true
fi
# The relay's log would go with the credentials, so its request lines (one per refused
# request, no credentials) go into the job log first, and to a copy the failure report
# reads. Only those lines: anything else there, such as a traceback, can quote the
# Authorization header the relay was building.
lines="$(grep '^relay: ' "$AUTH_DIR/relay.log" 2>/dev/null)"
if [ -n "$lines" ]; then
  echo "::group::CodeBoarding relay log"
  printf '%s\n' "$lines"
  echo "::endgroup::"
  printf '%s\n' "$lines" >> "$RUNNER_TEMP/codeboarding-relay.log"
fi
rm -rf "$AUTH_DIR"
