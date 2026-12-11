#!/usr/bin/env bash
#
# Build the client's pages into ../release/client, the folder the server
# serves them from (release/pages.py). Commit the result with the change.
set -euo pipefail
cd "$(dirname "$0")"

OUT=../release/client

# The tests route is for development only: hide it from the build.
FROM="src/routes/tests/+page.svelte"
TO="src/routes/tests/_page.svelte"
restore() { if [ -f "$TO" ]; then mv "$TO" "$FROM"; fi; }
trap restore EXIT
if [ -f "$FROM" ]; then mv "$FROM" "$TO"; fi

npm run build
rm -rf build/_app

# Replace the output wholesale, so it holds exactly this build: nothing in it is
# edited by hand (hand-written pages live in static/, which the build copies).
rm -rf "$OUT"
mkdir -p "$OUT"
cp -R build/. "$OUT"/
