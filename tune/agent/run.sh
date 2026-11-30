#!/usr/bin/env bash
# Full agent retrain/eval once collection is done (PLAN steps 5-7). Writes only tune/agent/out-<tag>/ and gitignored
# data files; never touches src/weights.ts.
#   bash tune/agent/run.sh [tag=full] [raw=/workspace/motorprint-agent-data/raw]
set -euo pipefail
cd "$(dirname "$0")/../.."
TAG="${1:-full}"; RAW="${2:-/workspace/motorprint-agent-data/raw}"; KIT=/workspace/motorprint-agent-kit
CONV="/workspace/motorprint-agent-data/sessions-$TAG"
node "$KIT/to-train.mjs" "$RAW/grokbot" "$CONV" cu-agent            # fixed split by batch
npx tsx train/featurize.ts --humans real --extra "$CONV" --out "data/features-agent-$TAG.json"
mkdir -p bench/data && ln -sfn "$RAW" "bench/data/raw-$TAG"
BENCH_RAW="raw-$TAG" BENCH_WINDOWS="windows-agent-$TAG.jsonl" npx tsx bench/featurize.ts
OOD=$(ls "$RAW" | grep -v '^grokbot$' | paste -sd, -)
python3 tune/agent/ft_agent.py --features "data/features-agent-$TAG.json" --windows "bench/data/windows-agent-$TAG.jsonl" \
  --raw "$RAW" --agent grokbot --ood "$OOD" --tag "$TAG"
echo "report: tune/agent/out-$TAG/REPORT.md"
