#!/usr/bin/env bash
# Step 8 sweep: both payment kinds, several rates, 3 seeds each; a fresh network per run.
# About 1.5-2 minutes per run (30 runs by default: ~1 hour). Override with RATES/SEEDS/DURATION/KINDS.
# Results: results/load-<kind>-r<rate>-s<seed>.{csv,json}; full output also in results/sweep.log
set -euo pipefail
RATES=${RATES:-"50 75 100 125 150"}
SEEDS=${SEEDS:-"1 2 3"}
DURATION=${DURATION:-30}
KINDS=${KINDS:-"public private"}
mkdir -p results
for rate in $RATES; do
  for seed in $SEEDS; do
    for kind in $KINDS; do
      echo "=== $kind rate=$rate seed=$seed" | tee -a results/sweep.log
      uv run dswift-load --kind "$kind" --rate "$rate" --seed "$seed" --duration "$DURATION" 2>&1 | tee -a results/sweep.log
    done
  done
done
