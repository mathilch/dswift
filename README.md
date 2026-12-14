# dswift: confidential interbank payments on a permissioned blockchain

Code and raw results for the report *dswift: Confidential Interbank Payments on a Permissioned
Blockchain* (Advanced Topics in Distributed Systems, Reykjavik University, 2026).

Banks settle payments on a shared permissioned chain (CometBFT, one validator per bank) without
showing them to each other. Only the two banks involved see a payment: the chain stores its ID and
a salted hash, the ISO 20022 pacs.008 message goes encrypted from bank to bank, and banks settle
the net amount on the chain. Every bank also publishes a proof of its liabilities: a Merkle sum
tree with Pedersen commitments, which lets each customer check that their balance is counted
without seeing anyone else's.

## Contents

| Path | Contents |
|---|---|
| `src/dswift/` | the implementation (see [Code](#code)) |
| `tests/` | 102 tests |
| `scripts/` | load sweep, plots, audit benchmark, demo traffic, protobuf generation |
| `proto/` | protobuf definitions of the transactions |
| `results/` | raw results of every experiment in the report (see [Results](#results)) |

## Requirements

- Linux (tested on Debian 13 with an Intel i7-9750H, 6 cores, 12 threads). macOS should work
  but is untested, and there the load test cannot measure CPU use, because it reads `/proc`.
  Windows is not supported.
- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- [CometBFT](https://github.com/cometbft/cometbft) v0.38 on `PATH`
- Free local ports: 8000–8003 (bank services), 26656–26698 (nodes), 9000 (wallet)

```
uv sync
uv run pytest -q && uv run pyright && uv run ruff check src tests
```

The protobuf code is generated into `src/` (`scripts/gen_proto.sh` regenerates it).

## Reproducing the results

Each experiment starts its own fresh network on the same ports as the local network below, so stop
that first.

| Report | Command | Output | Time |
|---|---|---|---|
| Fault scenarios (Section 5.1) | `uv run dswift-faults` | `results/faults.json` | about 3 min |
| Load test (Section 5.2) | `scripts/sweep.sh` | `results/load-<kind>-r<rate>-s<seed>.{csv,json}`, `results/sweep.log` | about 1 hour |
| Load test figures as PDF | `uv run --with matplotlib python scripts/plots.py` | `results/figures/` | seconds |
| Cost of auditing (Section 5.4) | `uv run python scripts/audit_bench.py` | `results/audit-bench.json` | under 1 min |

How the report's numbers come from these files:
- Each load run writes one `.csv` (one row per payment) and one `.json` (summary).
- Every value in the load table and figures is the mean of the three seeds; error bars span the
  lowest and the highest seed.
- Latency is `latency_accept_s`.
- "Busiest bank CPU" is the highest value among the four bank services in `cpu_while_sending`.
- `scripts/sweep.sh` takes `RATES`, `SEEDS`, `DURATION` and `KINDS` from the environment, for a
  shorter run.
- `uv run dswift-faults --list` shows the scenarios; `uv run dswift-faults validator-crash` runs
  one.

Absolute numbers depend on the machine and, on a laptop, on its power settings. What should hold
elsewhere: a private payment takes one block more than a public one, and the block interval stays
flat as blocks fill up.

## Run the local network

4 banks, each with its validator node, ABCI app and bank service, plus a read-only observer node,
all on 127.0.0.1:

```
uv run dswift-localnet build    # deletes and recreates localnet/, with fresh keys and accounts
uv run dswift-localnet run      # Ctrl+C stops everything; logs in localnet/logs/
```

| | BANKA | BANKB | BANKC | BANKD | observer |
|---|---|---|---|---|---|
| bank service | :8000 | :8001 | :8002 | :8003 | |
| node RPC | :26657 | :26667 | :26677 | :26687 | :26697 |

## Demo

```
uv run dswift-localnet run      # terminal 1
uv run dswift-wallet            # terminal 2, then open http://127.0.0.1:9000
```

The page has two halves. On the left, you are a customer at one of the four banks; on the right is
the chain as every member bank sees it, read live from the observer node.

1. **Open accounts.** Pick BANKB, open accounts for Bob (EUR 1,000) and Carol (EUR 500); pick BANKA
   and open one for Alice (EUR 1,000). Accounts live in each bank's own database, not on the chain.
2. **Alice pays Bob EUR 250, "Rent October".** Her payment goes from created to accepted in about
   2.5 s. On the right, two transactions marked "your payment" appear: BANKA commits a payment to
   BANKB (a payment ID and a hash), then BANKB accepts it. No amount, no accounts, no names.
3. **Switch to Bob at BANKB.** He sees "From Alice, Rent October, +EUR 250.00": his bank decrypted
   the message, checked it against the hash on the chain, accepted it, and credited Bob once its
   acceptance was in a block.
4. **Settle.** Under bank operations, with BANKA selected, settle with BANKB: one transaction moves
   the net EUR 250 between the banks' settlement accounts. Only that net amount is public.
5. **Is Bob's money counted?** As Bob, run an audit (bank operations) and click "Check my balance".
   The app gets the proof from BANKB and the root from the observer node, and checks it itself:
   Bob's EUR 1,250 is in BANKB's total of EUR 1,750, and he learns nothing about Carol. The audit
   also appears on the right, with only the total.
6. **A bank that hides part of Bob's balance is caught.** Tick "Simulate a bank that hides part of
   my balance" and check again: not verified.

Optional, after step 4: `uv run python scripts/traffic.py --rate 30` in a third terminal sends
background payments between accounts of its own, so blocks fill up while the block time stays
about 1.3 s. Ctrl+C stops it.

The same steps without the wallet: the banks' HTTP API (http://127.0.0.1:8000/docs lists it, per
bank on ports 8000–8003) and `uv run dswift balance BANKA`, `dswift pay`, `dswift verify BANKB-0001`
(`--save`/`--proof` to check a saved proof).

## Code

| Package | Contents |
|---|---|
| `dswift.core` | transaction types and wire format, keys, payload crypto (libsodium), pacs.008, proof of liabilities, bank directory, typed JSON access |
| `dswift.chain` | the ABCI app: state, transaction rules (deterministic) |
| `dswift.bank` | the bank service: ledger, SQLite store, node client, chain client, watcher, private payments, audits, HTTP API |
| `dswift.tools` | `dswift` CLI, `dswift-wallet` (the customer's web app), `dswift-localnet`, `dswift-faults`, `dswift-load`, `dswift-remote` |

## Results

| Path | Contents |
|---|---|
| `results/faults.json` | the five fault scenarios: pass or fail, steps and timings |
| `results/load-*-s[123].{csv,json}` | the 30 load-test runs used in the report |
| `results/sweep.log` | console output of the sweep |
| `results/figures/` | the load-test figures as PDF and PNG |
| `results/audit-bench.json` | audit build times, proof and transaction sizes, and the machine |
| `results/pre-refactor/` | an earlier sweep, from before a refactor of the code; not used in the report |

## What cannot be reproduced from this material

- **Not saved as result files:** the message and transaction sizes in the report's size table
  (computed from the encoding code), the profiling percentages (py-spy on a bank process during a
  load run), and the slower blocks while a proposer was down (seen in the logs during
  development).
- **Keys** are generated by `dswift-localnet build` into `localnet/keys/` and are not included.
















































































































































