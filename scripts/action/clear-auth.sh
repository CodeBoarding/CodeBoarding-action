#!/usr/bin/env bash
# Stops the credential relay and deletes the resolved credentials. with-auth.sh
# calls it after its command; the action also runs it once at the end, so a step
# that kept credentials for the next one never leaves them behind.
#
# The relay's log holds no credentials and is the only record of what the proxy
# answered, so it moves to the diagnostics directory a failed run uploads.
AUTH_DIR="${RUNNER_TEMP}/codeboarding-auth"
if [ -s "$AUTH_DIR/relay.pid" ]; then
  kill "$(cat "$AUTH_DIR/relay.pid")" 2>/dev/null || true
fi
if [ -f "$AUTH_DIR/relay.log" ]; then
  mkdir -p "$RUNNER_TEMP/codeboarding-diagnostics"
  cat "$AUTH_DIR/relay.log" >> "$RUNNER_TEMP/codeboarding-diagnostics/relay.log"
fi
rm -rf "$AUTH_DIR"
