#!/usr/bin/env bash
# Stores the Strava session cookie as the STRAVA_SESSION GitHub secret.
# Copy any strava.com XHR request as cURL from DevTools first, or pass the
# cookie value as the first argument.
set -euo pipefail

raw="${1:-}"
if [[ -z "$raw" ]]; then
    for cmd in "xclip -selection clipboard -o" "xsel --clipboard --output" "wl-paste --no-newline"; do
        if command -v "${cmd%% *}" >/dev/null && raw="$($cmd 2>/dev/null)" && [[ -n "$raw" ]]; then
            break
        fi
        raw=""
    done
fi
if [[ -z "$raw" ]]; then
    echo "Clipboard is empty or unreadable, pass the cookie as an argument." >&2
    exit 1
fi

cookie="$(grep -oE '_strava4_session=[A-Za-z0-9]+' <<<"$raw" | head -n1 | cut -d= -f2 || true)"
if [[ -z "$cookie" && "$raw" =~ ^[a-z0-9]{20,}$ ]]; then
    cookie="$raw"
fi
if [[ -z "$cookie" ]]; then
    echo "Could not find _strava4_session in the clipboard." >&2
    exit 1
fi

status="$(curl -s -o /dev/null -w '%{http_code}' \
    -H 'X-Requested-With: XMLHttpRequest' -H 'Accept: application/json' \
    -b "_strava4_session=$cookie" \
    'https://www.strava.com/athlete/training_activities?page=1&per_page=1')"
if [[ "$status" != "200" ]]; then
    echo "Strava rejected the cookie (HTTP $status). Make sure you are logged in." >&2
    exit 1
fi

gh secret set STRAVA_SESSION --body "$cookie"
echo "STRAVA_SESSION updated."
