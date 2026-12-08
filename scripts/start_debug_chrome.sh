#!/usr/bin/env bash
# Optional: dedicated Chrome with remote debugging for sticky CAPTCHA cases.
# For normal unattended use, prefer headed auto-launch instead:
#   PLAYWRIGHT_HEADLESS=0  (default when DISPLAY is set)
# Pair with PLAYWRIGHT_CDP_URL=http://127.0.0.1:9222 only if needed.
set -euo pipefail

PORT="${PLAYWRIGHT_CDP_PORT:-9222}"
USER_DATA_DIR="${NEWS_CATCHER_CHROME_DIR:-/tmp/news-catcher-chrome}"
CHROME_BIN="${CHROME_BIN:-}"

if [[ -z "$CHROME_BIN" ]]; then
  if command -v google-chrome >/dev/null 2>&1; then
    CHROME_BIN=google-chrome
  elif command -v chromium-browser >/dev/null 2>&1; then
    CHROME_BIN=chromium-browser
  elif command -v chromium >/dev/null 2>&1; then
    CHROME_BIN=chromium
  else
    echo "No Chrome/Chromium found. Install Google Chrome or set CHROME_BIN." >&2
    exit 1
  fi
fi

if ss -ltn 2>/dev/null | grep -q ":${PORT} "; then
  echo "Something is already listening on port ${PORT}."
  echo "If it is this profile, you can use it as-is."
  echo "CDP URL: http://127.0.0.1:${PORT}"
  exit 0
fi

mkdir -p "$USER_DATA_DIR"
echo "Starting ${CHROME_BIN} (profile: ${USER_DATA_DIR}, CDP: ${PORT})"
echo "Optional fallback only — headed PLAYWRIGHT_HEADLESS=0 is preferred for unattended fetches."
exec "$CHROME_BIN" \
  --remote-debugging-port="$PORT" \
  --user-data-dir="$USER_DATA_DIR" \
  --no-first-run \
  --no-default-browser-check \
  "about:blank"
