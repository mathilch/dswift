#!/usr/bin/env bash
# Start 5 ABCI apps and 5 CometBFT nodes (4 validators + observer). Ctrl+C stops everything.
set -euo pipefail
mkdir -p localnet/logs
trap 'kill $(jobs -p) 2>/dev/null' INT TERM EXIT
for i in 0 1 2 3 4; do
  .venv/bin/python -m dswift.chain.abci --port $((26658 + 10*i)) > "localnet/logs/app$i.log" 2>&1 &
done
sleep 1  # let the apps listen before the nodes connect
for i in 0 1 2 3 4; do
  cometbft node --home "localnet/node$i" > "localnet/logs/node$i.log" 2>&1 &
done
echo "running: logs in localnet/logs, Ctrl+C to stop"
sleep 2  # let the nodes start producing blocks
banks=(BANKA BANKB BANKC BANKD)
for i in 0 1 2 3; do
  .venv/bin/python -m dswift.bank.service --bank "${banks[$i]}" --port $((8000 + i)) \
    --rpc "http://127.0.0.1:$((26657 + 10*i))" > "localnet/logs/bank$i.log" 2>&1 &
done
wait
