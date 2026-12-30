#!/usr/bin/env bash
# Put the current gh-pages tip on the public address (Cloudflare static assets).
# The tip is re-read here, so what is served is always the last published tree.
set -euo pipefail
if [ -z "${CLOUDFLARE_API_TOKEN:-}" ]; then
  echo "::notice::Cloudflare token is not set yet; only the gh-pages branch was updated"
  exit 0
fi
out="$RUNNER_TEMP/site-deploy"
mkdir -p "$out"
cp deploy/package.json deploy/package-lock.json "$out/"
# The token is not visible to the install step.
(cd "$out" && env -u CLOUDFLARE_API_TOKEN npm ci --ignore-scripts --no-audit --no-fund --silent)
for attempt in 1 2 3; do
  git fetch --no-tags --depth=1 origin refs/heads/gh-pages
  python3 tools/site_export.py . FETCH_HEAD "$out" polarmeter-site
  if (cd "$out" && timeout 90 ./node_modules/.bin/wrangler deploy --config wrangler.json); then
    exit 0
  fi
  sleep $((attempt * 5))
done
echo "::error::Cloudflare deploy failed three times; the public site still shows the previous data"
exit 1
