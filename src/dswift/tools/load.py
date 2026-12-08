"""Load generator: offered load against a fresh local network, latencies read from the chain.

  uv run dswift-load --rate 20 --duration 30                  private payments, 20/s for 30 s
  uv run dswift-load --kind public --rate 20 --duration 30    public payments (level 1), the baseline

Open loop: payments start on a Poisson schedule regardless of how fast the system answers, so an
overloaded system shows up as growing latency, not as a generator that politely slows down
(no coordinated omission). One sending process per sender bank, so the generator keeps up; its
worst lag behind schedule is reported, and the run is marked invalid if it exceeds 1 s.

Timings come from the chain, read on the observer node, so no bank measures itself:
  submitted  the generator's clock when it sends the request to the sender's bank
  committed  commit time of the block holding the PaymentCommit (public: the PublicPayment)
  accepted   commit time of the block holding the receiver's accepting PaymentAck. This is final;
             the receiving bank credits its customer when its watcher sees that block (<= 0.5 s later)
A block's commit time is the BFT time in the NEXT block's header: the median of the validators'
precommit timestamps for it. All processes run on one machine, so they share one clock.

Each run builds a fresh network in localnet-load/ (same ports as the dev localnet, so stop that first).
Results: results/load-<kind>-r<rate>-s<seed>.csv (one row per payment) and .json (summary).
"""
import argparse
import asyncio
import contextlib
import csv
import json
import math
import multiprocessing
import os
import random
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import httpx

from dswift.bank.node import Block, ChainError, NodeClient
from dswift.chain.rules import Code
from dswift.core.jsonpath import get, get_int, get_str
from dswift.core.keys import DEFAULT_EXPIRY_BLOCKS
from dswift.core.pacs008 import uetr_str
from dswift.core.tx import PaymentAck, PaymentCommit
from dswift.tools.localnet import (
    BANKS,
    OBSERVER,
    Net,
    NetError,
    bank_url,
    build,
    check_ports_free,
    payment_request,
    rpc_url,
)

ROOT = Path("localnet-load")
RESULTS = Path("results")
DEPOSIT = 10**12   # per customer account, so no payment fails for lack of funds
AMOUNT = 100       # per payment (minor units)
SCAN_INTERVAL = 0.25


# ---------- what the generator sent ----------

@dataclass(frozen=True)
class Sent:
    """One request to a sender's bank, as the generator saw it."""
    kind: str
    sender: int
    receiver: int
    scheduled: float      # offset into the run at which it was due
    submitted: float      # wall clock (unix seconds) when it was sent
    http_s: float | None  # request duration; None if no response
    http_status: int | None
    payment_id: str       # UETR (private); "" for public
    block: int | None     # public: block the bank reported
    error: str


# ---------- what the chain recorded (read on the observer) ----------

class ChainLog:
    """Every block from `start` on: header times, our payments' commits/acks/expiries, and the
    result code of every tx (to count BAD_NONCE retries and duplicates)."""

    def __init__(self, start: int) -> None:
        self.next = start
        self.times: dict[int, float] = {}               # height -> header time
        self.tx_counts: dict[int, int] = {}             # height -> txs in the block
        self.commits: dict[str, int] = {}               # UETR -> height
        self.acks: dict[str, tuple[int, bool]] = {}     # UETR -> (height, accepted)
        self.expired: dict[str, int] = {}               # UETR -> height
        self.codes: dict[str, int] = {}                 # "Kind:CODE" -> count

    def commit_time(self, height: int) -> float | None:
        """When block `height` was committed: the BFT time in block height+1's header."""
        return self.times.get(height + 1)

    async def scan(self, node: NodeClient) -> None:
        """Read every block up to the observer's latest. A block whose results aren't saved yet
        (NodeClient.block raises) is read again on the next pass, never skipped."""
        latest = await node.latest_height()
        while self.next <= latest:
            self._record(await node.block(self.next))
            self.next += 1

    def _record(self, block: Block) -> None:
        h = block.height
        self.times[h] = block.time
        self.tx_counts[h] = len(block.txs)
        for t in block.txs:
            if t.tx is None:
                continue
            try:
                name = Code(t.code).name
            except ValueError:
                name = str(t.code)
            key = f"{type(t.tx.kind).__name__}:{name}"
            self.codes[key] = self.codes.get(key, 0) + 1
        for signed in block.executed():
            match signed.kind:
                case PaymentCommit(payment_id=pid):
                    self.commits[uetr_str(pid)] = h
                case PaymentAck(payment_id=pid, accepted=accepted):
                    self.acks[uetr_str(pid)] = (h, accepted)
                case _:
                    pass
        for pid in block.expired:
            self.expired[uetr_str(pid)] = h


# ---------- the run ----------

@dataclass(frozen=True)
class Config:
    kind: str          # "private" or "public"
    rate: float        # offered payments per second, all banks together
    duration: float    # seconds of sending
    accounts: int      # customer accounts per bank
    seed: int
    drain: float       # max seconds to wait for outstanding payments after sending stops


async def _send(http: httpx.AsyncClient, cfg: Config, sender: int, receiver: int, from_account: str,
                to_account: str, scheduled: float) -> Sent:
    """One payment request. Never raises: failures are recorded."""
    submitted = time.time()
    endpoint = "payments" if cfg.kind == "private" else "transfers"
    try:
        resp = await http.post(f"{bank_url(sender)}/{endpoint}",
                               json=payment_request(from_account, receiver, to_account, AMOUNT))
    except httpx.HTTPError as e:
        return Sent(cfg.kind, sender, receiver, scheduled, submitted, None, None, "", None, repr(e))
    http_s = time.time() - submitted
    data: object = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else None
    pid, block = get(data, "payment_id"), get(data, "block")
    error = "" if resp.status_code == 200 else str(get(data, "detail") or resp.text)[:200]
    return Sent(cfg.kind, sender, receiver, scheduled, submitted, http_s, resp.status_code,
                pid if isinstance(pid, str) else "", block if isinstance(block, int) else None, error)


async def _scanner(node: NodeClient, chain: ChainLog, stop: asyncio.Event) -> None:
    while not stop.is_set():
        with contextlib.suppress(ChainError):
            await chain.scan(node)
        await asyncio.sleep(SCAN_INTERVAL)


def _resolved(chain: ChainLog, s: Sent) -> bool:
    """Has this payment reached a final state on-chain (and do we know its blocks' commit times)?"""
    if s.http_status != 200:
        return True
    if s.kind == "public":
        return s.block is None or chain.commit_time(s.block) is not None
    if s.payment_id in chain.expired:
        return True
    ack = chain.acks.get(s.payment_id)
    return ack is not None and chain.commit_time(ack[0]) is not None


@dataclass(frozen=True)
class RunResult:
    sent: list[Sent]
    chain: ChainLog
    send_s: float     # how long sending actually took (> duration if the generator fell behind)
    worst_lag: float  # the generator's worst lag behind its schedule
    cpu: dict[str, float]  # CPU utilization per process while sending (1.0 = one core fully busy)


@dataclass(frozen=True)
class WorkerResult:
    """What one sending process did."""
    sent: list[Sent]
    send_s: float     # from the common start until its last payment was sent
    worst_lag: float  # its worst lag behind its schedule
    cpu: float        # its CPU utilization (1.0 = one full core)


def _worker(cfg: Config, sender: int, accounts: dict[int, list[str]], start_at: float) -> WorkerResult:
    """One sending process, for one sender bank, with its own event loop and HTTP client. Each
    sends at rate/4 on its own Poisson schedule; four independent Poisson processes add up to one
    at the full rate, with the sender chosen uniformly, as in a single generator. Separate
    processes because one Python process couldn't keep up with ~300 requests in flight at once."""
    return asyncio.run(_send_from(cfg, sender, accounts, start_at))


async def _send_from(cfg: Config, sender: int, accounts: dict[int, list[str]], start_at: float) -> WorkerResult:
    rng = random.Random(cfg.seed * 1000 + sender)
    rate = cfg.rate / len(BANKS)
    others = [b for b in range(len(BANKS)) if b != sender]
    limits = httpx.Limits(max_connections=2000, max_keepalive_connections=200)  # never the bottleneck
    async with httpx.AsyncClient(timeout=120, limits=limits) as http:
        await asyncio.sleep(max(0.0, start_at - time.monotonic()))  # monotonic: one clock for all processes
        cpu0 = time.process_time()
        tasks: list[asyncio.Task[Sent]] = []
        worst_lag, offset = 0.0, rng.expovariate(rate)
        while offset < cfg.duration:
            await asyncio.sleep(max(0.0, start_at + offset - time.monotonic()))
            worst_lag = max(worst_lag, time.monotonic() - start_at - offset)
            receiver = rng.choice(others)
            tasks.append(asyncio.create_task(_send(
                http, cfg, sender, receiver, rng.choice(accounts[sender]), rng.choice(accounts[receiver]), offset)))
            offset += rng.expovariate(rate)
        send_s = time.monotonic() - start_at
        sent = list(await asyncio.gather(*tasks))
        cpu = (time.process_time() - cpu0) / max(time.monotonic() - start_at, 1e-9)
    return WorkerResult(sent, send_s, worst_lag, round(cpu, 2))


async def run(cfg: Config, accounts: dict[int, list[str]], cpu_seconds: Callable[[], dict[str, float]]) -> RunResult:
    """Send from one process per sender bank, then wait until every payment is final (or `drain`
    runs out). This process only watches the chain. CPU use of every network process is sampled
    over the sending window: a single-threaded Python process near 1.0 is the bottleneck."""
    async with NodeClient(rpc_url(OBSERVER)) as node:
        chain, stop = ChainLog(await node.latest_height() + 1), asyncio.Event()
        scanner = asyncio.create_task(_scanner(node, chain, stop))

        loop = asyncio.get_running_loop()
        spawn = multiprocessing.get_context("spawn")  # fresh interpreters: no forked event loop state
        with ProcessPoolExecutor(max_workers=len(BANKS), mp_context=spawn) as pool:
            start_at = time.monotonic() + 3.0  # time for the workers to start and import
            futures = [loop.run_in_executor(pool, _worker, cfg, b, accounts, start_at) for b in range(len(BANKS))]
            await asyncio.sleep(max(0.0, start_at - time.monotonic()))
            cpu_before = cpu_seconds()
            results = await asyncio.gather(*futures)
            window = time.monotonic() - start_at
            cpu_after = cpu_seconds()

        sent = [s for r in results for s in r.sent]
        send_s = max(r.send_s for r in results)
        cpu = {name: round((cpu_after[name] - cpu_before[name]) / window, 2)
               for name in sorted(cpu_after) if name in cpu_before}
        cpu.update({f"generator{b}": r.cpu for b, r in enumerate(results)})
        print(f"sent {len(sent)} {cfg.kind} payments in {send_s:.1f} s; waiting for them to finish", flush=True)

        deadline = time.monotonic() + cfg.drain
        while not all(_resolved(chain, s) for s in sent) and time.monotonic() < deadline:
            await asyncio.sleep(SCAN_INTERVAL)
        stop.set()
        await scanner
    return RunResult(sent, chain, send_s, max(r.worst_lag for r in results), cpu)


# ---------- results ----------

@dataclass(frozen=True)
class Row:
    kind: str
    sender: str
    receiver: str
    submitted: float
    http_s: float | None
    http_status: int | None
    payment_id: str
    commit_height: int | None
    commit_s: float | None   # submitted -> committed
    accept_height: int | None
    accept_s: float | None   # submitted -> accepted (final); public: = commit_s
    outcome: str             # accepted | rejected | expired | unresolved | failed
    error: str


def _row(s: Sent, chain: ChainLog) -> Row:
    def since(height: int | None) -> float | None:
        t = chain.commit_time(height) if height is not None else None
        return round(t - s.submitted, 3) if t is not None else None

    if s.http_status != 200:
        return Row(s.kind, BANKS[s.sender], BANKS[s.receiver], s.submitted, s.http_s, s.http_status, s.payment_id,
                   None, None, None, None, "failed", s.error)
    if s.kind == "public":
        latency = since(s.block)
        return Row(s.kind, BANKS[s.sender], BANKS[s.receiver], s.submitted, s.http_s, s.http_status, "",
                   s.block, latency, s.block, latency, "accepted" if latency is not None else "unresolved", "")
    commit_h = chain.commits.get(s.payment_id)
    ack = chain.acks.get(s.payment_id)
    if ack is not None:
        outcome = "accepted" if ack[1] else "rejected"
    else:
        outcome = "expired" if s.payment_id in chain.expired else "unresolved"
    ack_h = ack[0] if ack is not None and ack[1] else None
    return Row(s.kind, BANKS[s.sender], BANKS[s.receiver], s.submitted, s.http_s, s.http_status, s.payment_id,
               commit_h, since(commit_h), ack_h, since(ack_h), outcome, "")


def percentiles(values: list[float]) -> dict[str, float]:
    """Nearest-rank p50/p95/p99, plus mean and max (seconds)."""
    if not values:
        return {}
    xs = sorted(values)

    def p(q: float) -> float:
        return xs[max(0, math.ceil(q * len(xs)) - 1)]
    return {k: round(v, 3) for k, v in
            {"p50": p(0.50), "p95": p(0.95), "p99": p(0.99), "mean": sum(xs) / len(xs), "max": xs[-1]}.items()}


LAG_LIMIT = 1.0  # seconds: beyond this the generator, not the system, set the pace
WINDOW = 5.0     # seconds per timeline window


def timeline(rows: list[Row]) -> list[dict[str, float]]:
    """Per WINDOW seconds of the run: how many payments were submitted and completed in it, and
    the commit/final latency of those submitted in it. Shows whether a run degraded steadily
    (overload: latency keeps growing) or at a moment (a stall)."""
    first = min((r.submitted for r in rows), default=0.0)
    windows: dict[int, dict[str, list[float]]] = {}

    def window(i: int) -> dict[str, list[float]]:
        return windows.setdefault(i, {"commit": [], "final": [], "submitted": [], "completed": []})
    for r in rows:
        w = window(int((r.submitted - first) // WINDOW))
        w["submitted"].append(r.submitted)
        if r.commit_s is not None:
            w["commit"].append(r.commit_s)
        if r.accept_s is not None:
            w["final"].append(r.accept_s)
            window(int((r.submitted + r.accept_s - first) // WINDOW))["completed"].append(r.accept_s)
    return [{"t": i * WINDOW,
             "submitted_per_s": round(len(w["submitted"]) / WINDOW, 1),
             "completed_per_s": round(len(w["completed"]) / WINDOW, 1),
             "commit_p50": percentiles(w["commit"]).get("p50", 0.0),
             "final_p50": percentiles(w["final"]).get("p50", 0.0),
             "final_p95": percentiles(w["final"]).get("p95", 0.0)}
            for i, w in sorted(windows.items())]


def summarize(cfg: Config, rows: list[Row], result: RunResult, money: dict[str, int]) -> dict[str, object]:
    chain, worst_lag = result.chain, result.worst_lag
    accepted = [r for r in rows if r.outcome == "accepted"]
    outcomes: dict[str, int] = {}
    for r in rows:
        outcomes[r.outcome] = outcomes.get(r.outcome, 0) + 1
    first = min((r.submitted for r in rows), default=0.0)
    done = sorted(r.submitted + r.accept_s for r in accepted if r.accept_s is not None)
    finish = done[-1] if done else first
    # Completion rate, first to last completion. Dividing by (last completion - first submission)
    # would add one latency to the time span and understate throughput at low load.
    throughput = (len(done) - 1) / (done[-1] - done[0]) if len(done) > 1 and done[-1] > done[0] else 0.0
    # Block stats over the measured window only (first submission to last acceptance), not the
    # idle tail while the run drains.
    window = sorted(h for h in chain.tx_counts
                    if (t := chain.commit_time(h)) is not None and first <= t <= finish)
    intervals = [chain.times[h + 1] - chain.times[h] for h in window]
    return {
        "config": asdict(cfg),
        "valid": worst_lag <= LAG_LIMIT,  # False: the generator fell behind, so the offered load wasn't
                                          # what was scheduled; treat the run as a lower bound at most
        "sent": len(rows),
        "offered_per_s": round(len(rows) / result.send_s, 2),  # actually offered, not scheduled
        "outcomes": outcomes,
        "throughput_per_s": round(throughput, 2),
        "latency_commit_s": percentiles([r.commit_s for r in accepted if r.commit_s is not None]),
        "latency_accept_s": percentiles([r.accept_s for r in accepted if r.accept_s is not None]),
        "latency_http_s": percentiles([r.http_s for r in rows if r.http_s is not None]),
        "blocks": len(window),
        "txs_per_block": percentiles([float(chain.tx_counts[h]) for h in window]),
        "block_interval_s": percentiles(intervals),
        "tx_results": dict(sorted(chain.codes.items())),
        "generator_worst_lag_s": round(worst_lag, 3),
        "timeline": timeline(rows),
        "cpu_while_sending": result.cpu,  # per process; 1.0 = one full core
        "cores": os.cpu_count(),
        "money": money,
    }


def check_money(net: Net, accounts_per_bank: int) -> dict[str, int]:
    """Conservation across all banks after the run: customer balances plus money in flight (debited
    at the sender, not final yet: created/pending) must equal the deposits, and no balance may be
    negative. Retried for a few seconds, because the sender's and receiver's watchers see the final
    block at slightly different moments."""
    expected = len(BANKS) * accounts_per_bank * DEPOSIT
    report: dict[str, int] = {}
    for _ in range(20):
        balances = in_flight = negative = 0
        for b in range(len(BANKS)):
            for account in net.accounts(b):
                balance = get_int(account, "balance")
                balances += balance
                negative += 1 if balance < 0 else 0
            for pay in net.payments(b):
                if get_str(pay, "direction") == "out" and get_str(pay, "status") in ("created", "pending"):
                    in_flight += get_int(pay, "amount")
        report = {"expected": expected, "balances": balances, "in_flight": in_flight,
                  "difference": balances + in_flight - expected, "negative_accounts": negative}
        if report["difference"] == 0:
            break
        time.sleep(0.5)
    return report


def write_results(cfg: Config, rows: list[Row], summary: dict[str, object]) -> Path:
    RESULTS.mkdir(exist_ok=True)
    stem = RESULTS / f"load-{cfg.kind}-r{cfg.rate:g}-s{cfg.seed}"  # one file per run, so repeats are kept
    with stem.with_suffix(".csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([fl.name for fl in fields(Row)])
        writer.writerows([list(asdict(r).values()) for r in rows])
    stem.with_suffix(".json").write_text(json.dumps(summary, indent=2) + "\n")
    return stem


def main() -> None:
    """Command line entry point (dswift-load)."""
    parser = argparse.ArgumentParser(description="open-loop load test on a fresh local network")
    parser.add_argument("--kind", choices=("private", "public"), default="private")
    parser.add_argument("--rate", type=float, default=10.0, help="offered payments per second (all banks)")
    parser.add_argument("--duration", type=float, default=30.0, help="seconds of sending")
    parser.add_argument("--accounts", type=int, default=5, help="customer accounts per bank")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--drain", type=float, default=DEFAULT_EXPIRY_BLOCKS * 1.5 + 30,
                        help="max seconds to wait for outstanding payments after sending")
    args = parser.parse_args()
    cfg = Config(kind=args.kind, rate=args.rate, duration=args.duration, accounts=args.accounts,
                 seed=args.seed, drain=args.drain)
    if cfg.rate <= 0 or cfg.duration <= 0 or cfg.accounts <= 0:
        raise SystemExit("rate, duration and accounts must be positive")

    try:
        check_ports_free()
        build(ROOT, DEFAULT_EXPIRY_BLOCKS)
        net = Net(ROOT)
        try:
            print("starting a fresh network ...", flush=True)
            net.start_all()
            accounts = {b: [net.open_account(b, f"customer{n}", DEPOSIT) for n in range(cfg.accounts)]
                        for b in range(len(BANKS))}
            result = asyncio.run(run(cfg, accounts, net.cpu_seconds))
            money = check_money(net, cfg.accounts)
        finally:
            net.stop_all()
    except NetError as e:
        raise SystemExit(str(e)) from e

    rows = [_row(s, result.chain) for s in result.sent]
    summary = summarize(cfg, rows, result, money)
    stem = write_results(cfg, rows, summary)
    print(json.dumps({k: v for k, v in summary.items() if k not in ("config", "timeline")}, indent=2))
    print("timeline (by submission window):")
    for w in timeline(rows):
        print(f"  t={w['t']:>4.0f}s  in {w['submitted_per_s']:6.1f}/s  out {w['completed_per_s']:6.1f}/s  "
              f"commit p50 {w['commit_p50']:5.2f}  final p50 {w['final_p50']:5.2f}  p95 {w['final_p95']:5.2f}")
    print(f"results in {stem}.csv / .json")


if __name__ == "__main__":
    main()
