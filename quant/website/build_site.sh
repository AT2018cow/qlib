#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../.."
site="${1:-_site}"
signals="${2:-quant/tests/fixtures/publication/website}"
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

# The default checkout is a frozen CI/emergency fixture, not daily production input.
if [ "$#" -lt 2 ]; then node --test quant/tests/test_publication_e2e.cjs; fi
mkdir -p "$site/signals"
cp quant/website/*.html quant/website/*.js quant/website/*.css quant/website/*.svg quant/website/*.png quant/website/*.ico "$site/"
cp quant/website/_headers "$site/"
cp "$signals"/*.csv "$signals"/*.json "$site/signals/"

for market in csi1000 csi500 csi300; do
  suffix="_${market}"
  if [ "$market" = csi1000 ]; then suffix=; fi
  python3 quant/website/build_index.py \
    --signals "$signals" \
    --market "$market" \
    --output "$site/signals/available_dates_v2${suffix}.json" \
    --legacy-output "$site/signals/available_dates${suffix}.json"
  test -s "$site/signals/available_dates_v2${suffix}.json"
  test -s "$site/signals/available_dates${suffix}.json"

  # Schema v3 is a separately validated account. Legacy schemas retain the legacy merge.
  python3 quant/code/ops/build_forward_performance.py \
    --signals "$signals" \
    --market "$market" \
    --output "$scratch/${market}_live.json"
  python3 quant/code/ops/merge_forward_performance.py \
    --prefix "$signals/${market}_backfill_performance.json" \
    --live "$scratch/${market}_live.json" \
    --output "$site/signals/${market}_forward_performance.json"
  test -s "$site/signals/${market}_forward_performance.json"
done

for asset in index.html methodology.html app.js _headers styles.css favicon.svg favicon-32.png favicon.ico apple-touch-icon.png; do
  test -s "$site/$asset"
done
