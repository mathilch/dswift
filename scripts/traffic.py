"""Background traffic for the demo: private payments between four "Traffic" accounts on the running
localnet, so the chain panel fills up while you present.

  uv run dswift-localnet run                 # terminal 1 (the demo network)
  uv run python scripts/traffic.py --rate 30 # terminal 3; Ctrl+C stops it

Opens one new account per bank (owner "Traffic", a large deposit), so the demo customers' balances
never move. Payments start on a Poisson schedule with a random sender and receiver bank, EUR 1.00
each. Prints a status line every 5 s. Payments already sent finish on the chain after Ctrl+C.
Keep the rate well below the ~140/s where private payments saturated in the load test.
"""
import argparse
import asyncio
import random
import time
from dataclasses import dataclass

import httpx

from dswift.core.jsonpath import get_str
from dswift.tools.localnet import BANKS, bank_url, payment_request

DEPOSIT = 10**12   # minor units, so no payment fails for lack of funds
AMOUNT = 100       # minor units per payment (EUR 1.00)
REPORT_EVERY = 5.0


@dataclass
class Counts:
    """What the script has sent so far, as the sending banks answered."""
    sent: int = 0
    ok: int = 0          # the sender's bank took the payment (HTTP 200)
    failed: int = 0
    last_error: str = ""


async def open_accounts(http: httpx.AsyncClient) -> list[str]:
    """One traffic account per bank, in bank order."""
    ids: list[str] = []
    for i in range(len(BANKS)):
        resp = await http.post(f"{bank_url(i)}/accounts", json={"owner": "Traffic", "deposit": DEPOSIT})
        resp.raise_for_status()
        ids.append(get_str(resp.json(), "account_id"))
    return ids


async def pay(http: httpx.AsyncClient, accounts: list[str], sender: int, receiver: int, counts: Counts) -> None:
    """One private payment. Never raises: failures are counted."""
    counts.sent += 1
    body = payment_request(accounts[sender], receiver, accounts[receiver], AMOUNT)
    try:
        resp = await http.post(f"{bank_url(sender)}/payments", json=body)
    except httpx.HTTPError as e:
        counts.failed += 1
        counts.last_error = repr(e)
        return
    if resp.status_code == 200:
        counts.ok += 1
    else:
        counts.failed += 1
        counts.last_error = f"{resp.status_code} {resp.text[:120]}"


async def run(rate: float, seed: int) -> None:
    rng = random.Random(seed)
    counts = Counts()
    in_flight: set[asyncio.Task[None]] = set()  # keep references so tasks aren't garbage-collected
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=100)
    async with httpx.AsyncClient(timeout=30, limits=limits) as http:
        accounts = await open_accounts(http)
        print(f"traffic accounts: {', '.join(accounts)}; sending {rate:g} private payments/s (Ctrl+C stops)",
              flush=True)
        start = time.monotonic()
        offset, next_report = 0.0, REPORT_EVERY
        while True:
            offset += rng.expovariate(rate)
            await asyncio.sleep(max(0.0, start + offset - time.monotonic()))
            sender = rng.randrange(len(BANKS))
            receiver = rng.choice([b for b in range(len(BANKS)) if b != sender])
            task = asyncio.create_task(pay(http, accounts, sender, receiver, counts))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
            if offset >= next_report:
                error = f"  last error: {counts.last_error}" if counts.failed else ""
                print(f"{offset:5.0f} s  sent {counts.sent}  ok {counts.ok}  failed {counts.failed}"
                      f"  waiting {len(in_flight)}{error}", flush=True)
                next_report += REPORT_EVERY


def main() -> None:
    parser = argparse.ArgumentParser(description="Background private payments on the running localnet.")
    parser.add_argument("--rate", type=float, default=30, help="payments per second, all banks together")
    parser.add_argument("--seed", type=int, default=1, help="random seed for timing and bank pairs")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    rate: float = args.rate
    seed: int = args.seed
    if rate <= 0:
        raise SystemExit("--rate must be positive")
    try:
        asyncio.run(run(rate, seed))
    except KeyboardInterrupt:
        print("stopped", flush=True)
    except httpx.HTTPError as e:
        raise SystemExit(f"couldn't reach the banks ({e!r}): is `uv run dswift-localnet run` running?") from e


if __name__ == "__main__":
    main()
