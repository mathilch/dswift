"""Fault scenarios: crash parts of a real local network and check that no money is lost.

  uv run dswift-faults                    every scenario, each on a fresh network
  uv run dswift-faults quorum-loss expiry some of them
  uv run dswift-faults --list

Each scenario builds a fresh network in localnet-faults/ and starts every process itself, so it
can kill and restart any one of them. Then it injects one fault and checks the outcome. The
network uses the same ports as the dev localnet, so stop that one first. Results (pass/fail and
timings) go to results/faults.json.

Processes: for each bank i in 0-3, app{i} (the ABCI app), node{i} (its CometBFT validator) and
bank{i} (the bank service); app4/node4 is the observer. A crash is SIGKILL: no shutdown code runs,
as if the machine lost power. A crashed app restarts empty and CometBFT replays every block into it.
"""
import argparse
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from dswift.bank.chain_client import field as json_field
from dswift.tools import localnet

ROOT = Path("localnet-faults")
RESULTS = Path("results/faults.json")
EXPIRY_BLOCKS = 20  # short, so the expiry scenario takes ~20 s instead of ~60 s
BANKS = ("BANKA", "BANKB", "BANKC", "BANKD")
A, B, D = 0, 1, 3   # bank indices used by the scenarios
DEPOSIT = 10_000
POLL = 0.25         # seconds between checks while waiting


class ScenarioFailed(Exception):
    """A check failed. The message says which."""


def rpc_url(i: int) -> str:
    return f"http://127.0.0.1:{localnet.ports(i)[1]}"


def bank_url(i: int) -> str:
    return f"http://127.0.0.1:{localnet.BANK_PORT + i}"


def _split(name: str) -> tuple[str, int]:
    """'node3' -> ('node', 3)."""
    return name[:-1], int(name[-1])


# ---------- process control ----------

class Net:
    """The local network's processes: start, crash and restart them one by one."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.http = httpx.Client(timeout=30)  # > CometBFT's 10 s broadcast_tx_commit timeout
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        (root / "logs").mkdir(parents=True, exist_ok=True)

    def _command(self, name: str) -> list[str]:
        """How each process is started (the same commands as scripts/run_localnet.sh)."""
        kind, i = _split(name)
        match kind:
            case "app":
                return [sys.executable, "-m", "dswift.chain.abci", "--port", str(localnet.ports(i)[2])]
            case "node":
                return ["cometbft", "node", "--home", str(localnet.node_home(self.root, i))]
            case "bank":
                return [sys.executable, "-m", "dswift.bank.service", "--bank", BANKS[i],
                        "--port", str(localnet.BANK_PORT + i), "--rpc", rpc_url(i),
                        "--keys", str(self.root / "keys"), "--directory", str(self.root / "banks.json"),
                        "--db", str(self.root / "banks" / f"{BANKS[i]}.sqlite")]
            case _:
                raise ValueError(f"unknown process {name!r}")

    def _ready(self, name: str) -> bool:
        """Is the process serving yet? app: accepts TCP; node: RPC answers; bank: API answers."""
        kind, i = _split(name)
        try:
            match kind:
                case "app":
                    with socket.create_connection(("127.0.0.1", localnet.ports(i)[2]), timeout=0.5):
                        return True
                case "node":
                    return self.http.get(f"{rpc_url(i)}/status").status_code == 200
                case _:
                    return self.http.get(f"{bank_url(i)}/accounts").status_code == 200
        except (OSError, httpx.HTTPError):
            return False

    def start(self, *names: str) -> None:
        """Start processes in order, each once the previous one is serving. Logs are appended,
        so a restarted process continues its old log."""
        for name in names:
            with (self.root / "logs" / f"{name}.log").open("ab") as log:
                proc = subprocess.Popen(self._command(name), stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True)  # Ctrl+C reaches only the harness
            self._procs[name] = proc
            deadline = time.monotonic() + 30
            while not self._ready(name):
                if proc.poll() is not None:
                    raise ScenarioFailed(f"{name} exited at startup; see {self.root}/logs/{name}.log")
                if time.monotonic() > deadline:
                    raise ScenarioFailed(f"{name} not serving after 30 s")
                time.sleep(POLL)

    def crash(self, *names: str) -> None:
        """SIGKILL: the process gets no chance to clean up."""
        for name in names:
            proc = self._procs.pop(name)
            proc.send_signal(signal.SIGKILL)
            proc.wait()

    def crash_validator(self, i: int) -> None:
        """A validator machine dies: its CometBFT node and its app."""
        self.crash(f"node{i}", f"app{i}")

    def start_validator(self, i: int) -> None:
        self.start(f"app{i}", f"node{i}")

    def start_all(self) -> None:
        """Apps, then nodes, then (once blocks are being made) the bank services."""
        self.start(*(f"app{i}" for i in range(localnet.NODES)))
        self.start(*(f"node{i}" for i in range(localnet.NODES)))
        wait_for("first blocks", lambda: self.height(0) >= 2, 30)
        self.start(*(f"bank{i}" for i in range(len(BANKS))))

    def cpu_seconds(self) -> dict[str, float]:
        """CPU time (user + system, all threads) used so far by each running process, from
        /proc (Linux). Sample twice and divide the difference by the wall time for utilization."""
        tick = os.sysconf("SC_CLK_TCK")
        usage: dict[str, float] = {}
        for name, proc in self._procs.items():
            try:
                stat = Path(f"/proc/{proc.pid}/stat").read_text()
            except OSError:
                continue
            rest = stat.rsplit(")", 1)[1].split()  # after "pid (comm)": rest[0] is field 3 (state)
            usage[name] = (int(rest[11]) + int(rest[12])) / tick  # fields 14 (utime) and 15 (stime)
        return usage

    def stop_all(self) -> None:
        """Graceful stop (SIGTERM), SIGKILL for anything still running after 5 s."""
        for proc in self._procs.values():
            proc.terminate()
        for proc in self._procs.values():
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self._procs.clear()
        self.http.close()

    # ---------- chain ----------

    def _rpc(self, i: int, method: str) -> object:
        body: object = self.http.get(f"{rpc_url(i)}/{method}").json()
        return body

    def height(self, i: int) -> int:
        """Latest committed block height known to node i."""
        h = json_field(self._rpc(i, "status"), "result", "sync_info", "latest_block_height")
        if not isinstance(h, str):
            raise ScenarioFailed(f"node{i} gave no height")
        return int(h)

    def app_state(self, i: int) -> tuple[int, str]:
        """(height, app hash) of node i's app: the app's own view of its state."""
        resp = self._rpc(i, "abci_info")
        h = json_field(resp, "result", "response", "last_block_height")
        app_hash = json_field(resp, "result", "response", "last_block_app_hash")
        if not (isinstance(h, str) and isinstance(app_hash, str)):
            raise ScenarioFailed(f"node{i} gave no abci_info")
        return int(h), app_hash

    # ---------- banks ----------

    def _json(self, resp: httpx.Response, what: str) -> object:
        if resp.status_code != 200:
            raise ScenarioFailed(f"{what}: HTTP {resp.status_code} {resp.text}")
        body: object = resp.json()
        return body

    def open_account(self, bank: int, owner: str, deposit: int) -> str:
        data = self._json(self.http.post(f"{bank_url(bank)}/accounts", json={"owner": owner, "deposit": deposit}),
                          f"open account at {BANKS[bank]}")
        account = json_field(data, "account_id")
        if not isinstance(account, str):
            raise ScenarioFailed("no account_id in response")
        return account

    def balance(self, bank: int, account: str) -> int:
        data = self._json(self.http.get(f"{bank_url(bank)}/accounts/{account}"), f"balance of {account}")
        value = json_field(data, "balance")
        if not isinstance(value, int):
            raise ScenarioFailed("no balance in response")
        return value

    def pay(self, bank: int, from_account: str, to_bank: int, to_account: str, amount: int) -> tuple[str, str]:
        """A private payment. Returns (UETR, status right after the request)."""
        data = self._json(self.http.post(f"{bank_url(bank)}/payments", json={
            "from_account": from_account, "to_bank": BANKS[to_bank], "to_account": to_account,
            "creditor_name": "Customer", "amount": amount}), f"payment from {BANKS[bank]}")
        uetr, status = json_field(data, "payment_id"), json_field(data, "status")
        if not (isinstance(uetr, str) and isinstance(status, str)):
            raise ScenarioFailed("no payment_id/status in response")
        return uetr, status

    def status(self, bank: int, uetr: str) -> str | None:
        """A payment's status at one bank, or None if that bank has no record of it."""
        resp = self.http.get(f"{bank_url(bank)}/payments/{uetr}")
        if resp.status_code == 404:
            return None
        value = json_field(self._json(resp, f"status of {uetr}"), "status")
        return value if isinstance(value, str) else None


# ---------- waiting and checking ----------

def wait_for(what: str, check: Callable[[], bool], timeout: float) -> float:
    """Poll until `check` is true; return the seconds it took. A failing request counts as false."""
    start = time.monotonic()
    while True:
        try:
            if check():
                return time.monotonic() - start
        except (httpx.HTTPError, ScenarioFailed):
            pass
        if time.monotonic() - start > timeout:
            raise ScenarioFailed(f"timed out after {timeout:.0f} s waiting for: {what}")
        time.sleep(POLL)


def holds(what: str, check: Callable[[], bool], seconds: float) -> None:
    """`check` must stay true for `seconds` (e.g. "credited exactly once", "chain stays halted")."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not check():
            raise ScenarioFailed(f"stopped holding: {what}")
        time.sleep(POLL)


def expect(what: str, ok: bool) -> None:
    if not ok:
        raise ScenarioFailed(what)


class Log:
    """What a scenario checked and measured."""

    def __init__(self) -> None:
        self.steps: list[str] = []
        self.metrics: dict[str, float] = {}

    def ok(self, text: str) -> None:
        print(f"  ok  {text}", flush=True)
        self.steps.append(text)

    def metric(self, name: str, seconds: float) -> None:
        self.metrics[name] = round(seconds, 2)


# ---------- scenarios ----------

def validator_crash(net: Net, log: Log) -> None:
    """BANKD's validator crashes (node + app). 3 of 4 is still a quorum, so the chain goes on;
    BANKD can't answer until its node is back, then catches up and finishes the payment."""
    alice, bob, dave = net.open_account(A, "alice", DEPOSIT), net.open_account(B, "bob", 0), net.open_account(D, "dave", 0)
    net.crash_validator(D)
    h = net.height(A)
    t = wait_for("3 more blocks without node3", lambda: net.height(A) >= h + 3, 15)
    log.ok(f"node3 down: chain still makes blocks (3 in {t:.1f} s)")

    p1, _ = net.pay(A, alice, B, bob, 1000)
    t = wait_for("A->B accepted", lambda: net.status(A, p1) == "accepted" and net.balance(B, bob) == 1000, 20)
    log.ok(f"payment between healthy banks completes ({t:.1f} s)")

    p2, _ = net.pay(A, alice, D, dave, 500)
    wait_for("A->D committed", lambda: net.status(A, p2) == "pending", 20)
    holds("A->D waits for BANKD", lambda: net.status(A, p2) == "pending", 3)
    log.ok("payment to BANKD is committed on-chain and waits (BANKD can't verify it without its node)")

    start = time.monotonic()
    net.start_validator(D)
    t = wait_for("node3 catches up", lambda: net.height(D) >= net.height(A) - 1, 60)
    log.metric("catch_up_s", time.monotonic() - start)
    log.ok(f"node3 restarted, its app replayed the chain from genesis and caught up ({t:.1f} s)")

    def same_state() -> bool:
        (h0, hash0), (h3, hash3) = net.app_state(A), net.app_state(D)
        return h0 == h3 and hash0 == hash3
    wait_for("same app hash on node0 and node3", same_state, 10)
    log.ok("node3's replayed state has the same app hash as node0's (deterministic replay)")

    t = wait_for("A->D accepted", lambda: net.status(A, p2) == "accepted" and net.balance(D, dave) == 500, 30)
    log.metric("payment_after_restart_s", time.monotonic() - start)
    log.ok(f"BANKD verifies and accepts the waiting payment ({t:.1f} s after catch-up)")
    holds("dave credited exactly once", lambda: net.balance(D, dave) == 500, 3)
    expect("alice debited exactly once", net.balance(A, alice) == DEPOSIT - 1500)
    log.ok("dave credited once, alice debited once")


def quorum_loss(net: Net, log: Log) -> None:
    """Two validators crash: 2 of 4 is below the 2/3 quorum, so the chain halts (safety over
    liveness). A payment made during the halt waits; nothing is lost and it completes once one
    validator returns."""
    alice, bob = net.open_account(A, "alice", DEPOSIT), net.open_account(B, "bob", 0)
    net.crash_validator(2)
    net.crash_validator(3)
    halted_at = net.height(A)
    holds("chain halted", lambda: net.height(A) <= halted_at + 1, 5)  # one block may already be in flight
    halted_at = net.height(A)
    log.ok(f"nodes 2 and 3 down: chain halted at block {halted_at}")

    start = time.monotonic()
    p, status = net.pay(A, alice, B, bob, 700)
    submit_s = time.monotonic() - start
    log.metric("submit_during_halt_s", submit_s)
    expect(f"payment status during halt is 'created' (got {status!r})", status == "created")
    expect("alice debited", net.balance(A, alice) == DEPOSIT - 700)
    holds("bob not credited during halt", lambda: net.balance(B, bob) == 0 and net.height(A) == halted_at, 3)
    log.ok(f"payment during halt: taken by BANKA, waits in the mempool (request took {submit_s:.1f} s)")

    start = time.monotonic()
    net.start_validator(2)
    t = wait_for("first block after restart", lambda: net.height(A) > halted_at, 60)
    log.metric("resume_after_restart_s", t)
    log.ok(f"node2 back: quorum restored, chain resumes ({t:.1f} s)")

    t = wait_for("payment accepted", lambda: net.status(A, p) == "accepted" and net.balance(B, bob) == 700, 30)
    log.metric("payment_after_restart_s", time.monotonic() - start)
    log.ok(f"the waiting payment completes ({t:.1f} s after resume)")

    net.start_validator(3)
    wait_for("node3 catches up", lambda: net.height(D) >= net.height(A) - 1, 60)
    holds("bob credited exactly once", lambda: net.balance(B, bob) == 700, 3)
    log.ok("node3 back and caught up; bob credited once")


def receiver_offline(net: Net, log: Log) -> None:
    """The receiving bank's service is down when a payment is committed. The sender keeps the
    sealed payload in its outbox and retries; the receiver finishes the payment when it returns."""
    alice, bob = net.open_account(A, "alice", DEPOSIT), net.open_account(B, "bob", 0)
    net.crash("bank1")
    p, _ = net.pay(A, alice, B, bob, 1200)
    wait_for("committed", lambda: net.status(A, p) == "pending", 20)
    holds("waits for BANKB", lambda: net.status(A, p) == "pending", 3)
    log.ok("BANKB offline: payment committed on-chain, payload waits in BANKA's outbox")

    start = time.monotonic()
    net.start("bank1")
    t = wait_for("accepted", lambda: net.status(A, p) == "accepted" and net.balance(B, bob) == 1200, 30)
    log.metric("payment_after_restart_s", time.monotonic() - start)
    log.ok(f"BANKB back: payload delivered, verified, accepted ({t:.1f} s)")
    holds("bob credited exactly once", lambda: net.balance(B, bob) == 1200, 3)
    log.ok("bob credited once")


def sender_restart(net: Net, log: Log) -> None:
    """The sending bank crashes while its payload is undelivered. The payload is in its SQLite
    outbox, so after the restart the reconcile loop delivers it."""
    alice, bob = net.open_account(A, "alice", DEPOSIT), net.open_account(B, "bob", 0)
    net.crash("bank1")
    p, _ = net.pay(A, alice, B, bob, 800)
    wait_for("committed", lambda: net.status(A, p) == "pending", 20)
    net.crash("bank0")
    log.ok("BANKB offline, then BANKA crashes with the payload still undelivered")

    net.start("bank1")
    holds("BANKB can't have the payload", lambda: net.status(B, p) is None, 3)
    log.ok("BANKB back but has no record: the payload exists only in BANKA's outbox")

    start = time.monotonic()
    net.start("bank0")
    t = wait_for("accepted", lambda: net.status(A, p) == "accepted" and net.balance(B, bob) == 800, 30)
    log.metric("payment_after_restart_s", time.monotonic() - start)
    log.ok(f"BANKA restarted: outbox delivered, payment accepted ({t:.1f} s)")
    holds("credited once", lambda: net.balance(B, bob) == 800, 3)
    expect("alice debited exactly once", net.balance(A, alice) == DEPOSIT - 800)
    log.ok("bob credited once, alice debited once")


def expiry(net: Net, log: Log) -> None:
    """The receiver stays offline past the deadline. The chain expires the payment, the sender
    refunds its customer, and the receiver, back later, never credits it."""
    alice, bob = net.open_account(A, "alice", DEPOSIT), net.open_account(B, "bob", 0)
    net.crash("bank1")
    p, _ = net.pay(A, alice, B, bob, 900)
    wait_for("committed", lambda: net.status(A, p) == "pending", 20)
    expect("alice debited", net.balance(A, alice) == DEPOSIT - 900)
    log.ok(f"BANKB offline; payment committed, expires after {EXPIRY_BLOCKS} blocks")

    t = wait_for("expired", lambda: net.status(A, p) == "expired", EXPIRY_BLOCKS * 2 + 10)
    log.metric("expired_after_s", t)
    expect("alice refunded", net.balance(A, alice) == DEPOSIT)
    log.ok(f"payment expired on-chain, alice refunded ({t:.1f} s)")

    net.start("bank1")
    holds("BANKB never credits", lambda: net.status(B, p) is None and net.balance(B, bob) == 0, 5)
    log.ok("BANKB back: no payload delivered, bob not credited")


@dataclass(frozen=True)
class Scenario:
    name: str
    run: Callable[[Net, Log], None]


SCENARIOS = (
    Scenario("validator-crash", validator_crash),
    Scenario("quorum-loss", quorum_loss),
    Scenario("receiver-offline", receiver_offline),
    Scenario("sender-restart", sender_restart),
    Scenario("expiry", expiry),
)


@dataclass(frozen=True)
class Result:
    name: str
    passed: bool
    error: str | None
    seconds: float
    steps: list[str] = field(default_factory=list[str])
    metrics: dict[str, float] = field(default_factory=dict[str, float])


def _summary(scenario: Scenario) -> str:
    """First sentence of the scenario's docstring, on one line."""
    return " ".join((scenario.run.__doc__ or "").split(".")[0].split())


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def run_scenario(scenario: Scenario) -> Result:
    """Fresh network, start everything, run the scenario, stop everything (even on failure)."""
    print(f"\n== {scenario.name}: {_summary(scenario)}", flush=True)
    with contextlib.redirect_stdout(io.StringIO()):  # build() prints the port table
        localnet.build(ROOT, EXPIRY_BLOCKS)
    net, log = Net(ROOT), Log()
    start = time.monotonic()
    error: str | None = None
    try:
        net.start_all()
        scenario.run(net, log)
    except ScenarioFailed as e:
        error = str(e)
        print(f"  FAIL {error}  (logs in {ROOT}/logs)", flush=True)
    finally:
        net.stop_all()
    return Result(scenario.name, error is None, error, round(time.monotonic() - start, 1), log.steps, log.metrics)


def main() -> None:
    """Command line entry point (dswift-faults)."""
    names = [s.name for s in SCENARIOS]
    parser = argparse.ArgumentParser(description="run fault scenarios against a fresh local network")
    parser.add_argument("scenarios", nargs="*", metavar="scenario", help=f"default: all of {', '.join(names)}")
    parser.add_argument("--list", action="store_true", help="list the scenarios and exit")
    args = parser.parse_args()
    if args.list:
        for s in SCENARIOS:
            print(f"{s.name:17} {_summary(s)}")
        return
    chosen: list[str] = args.scenarios or names
    unknown = sorted(set(chosen) - set(names))
    if unknown:
        raise SystemExit(f"unknown scenario(s): {', '.join(unknown)}")
    if any(_port_open(p) for p in (localnet.ports(0)[1], localnet.BANK_PORT)):
        raise SystemExit("ports in use: stop the running localnet first")

    results = [run_scenario(s) for s in SCENARIOS if s.name in chosen]
    RESULTS.parent.mkdir(exist_ok=True)
    RESULTS.write_text(json.dumps([asdict(r) for r in results], indent=2) + "\n")
    print()
    for r in results:
        print(f"{'PASS' if r.passed else 'FAIL'}  {r.name:17} {r.seconds:6.1f} s  {r.metrics}")
    print(f"results in {RESULTS}")
    if not all(r.passed for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
