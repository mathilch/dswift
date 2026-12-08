"""The local dswift network: 4 validator nodes (one per bank) and 1 observer node, each with its ABCI
app, plus the 4 bank services, all on 127.0.0.1.

  uv run dswift-localnet build [--root localnet] [--expiry-blocks 60]   create it (deletes the old one)
  uv run dswift-localnet run [--root localnet]                          start it; Ctrl+C stops it

Node i uses ports p2p 26656+10i, rpc 26657+10i, app 26658+10i; bank i's service listens on 8000+i.
The fault scenarios and the load generator build and run their own networks with the same layout
(and ports), through Net, so only one network can run at a time.

Processes: for each bank i in 0-3, app{i} (the ABCI app), node{i} (its CometBFT validator) and
bank{i} (the bank service); app4/node4 is the observer.
"""
import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from dswift.core import keys
from dswift.core.directory import save_directory
from dswift.core.jsonpath import JsonError, get_int, get_list, get_str

DEFAULT_ROOT = Path("localnet")
VALIDATORS = 4
OBSERVERS = 1
NODES = VALIDATORS + OBSERVERS
OBSERVER = NODES - 1                       # index of the observer node
BANKS = tuple(keys.bank_ids(VALIDATORS))  # bank i runs validator node i
BANK_PORT = 8000                           # bank i's service listens on BANK_PORT + i
POLL = 0.25                                # seconds between checks while waiting


class NetError(Exception):
    """A process didn't start or answer as expected. The message says which."""


def ports(i: int) -> tuple[int, int, int]:
    """(p2p, rpc, app) ports of node i."""
    base = 26656 + 10 * i
    return base, base + 1, base + 2


def rpc_url(i: int) -> str:
    return f"http://127.0.0.1:{ports(i)[1]}"


def bank_url(i: int) -> str:
    return f"http://127.0.0.1:{BANK_PORT + i}"


def node_home(root: Path, i: int) -> Path:
    """Folder of node i (its config, keys and data)."""
    return root / f"node{i}"


def payment_request(from_account: str, to_bank: int, to_account: str, amount: int) -> dict[str, object]:
    """Body of a request to a bank's POST /payments (private) or POST /transfers (public, which
    ignores the creditor's name)."""
    return {"from_account": from_account, "to_bank": BANKS[to_bank], "to_account": to_account,
            "creditor_name": "Customer", "amount": amount}


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def check_ports_free() -> None:
    """NetError if another network (a localnet, a fault or a load run) is using the ports."""
    if any(_port_open(port) for port in (ports(0)[1], BANK_PORT)):
        raise NetError("ports in use: stop the running network first")


def wait_for(what: str, check: Callable[[], bool], timeout: float) -> float:
    """Poll until `check` is true; return the seconds it took. A failing request counts as false."""
    start = time.monotonic()
    while True:
        try:
            if check():
                return time.monotonic() - start
        except (httpx.HTTPError, NetError, JsonError):
            pass
        if time.monotonic() - start > timeout:
            raise NetError(f"timed out after {timeout:.0f} s waiting for: {what}")
        time.sleep(POLL)


# ---------- building ----------

def _command_output(*cmd: str) -> str:
    """Run a command; on failure, stop and show its error output."""
    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(cmd)}\n{result.stderr or result.stdout}")
    return result.stdout.strip()


def set_toml(path: Path, section: str, key: str, value: str) -> None:
    """Set `key = value` inside [section] of a CometBFT config.toml ("" = top of file).
    value is a TOML literal, e.g. '"tcp://127.0.0.1:26657"' or 'true'."""
    lines = path.read_text().splitlines()
    current = ""
    for n, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
        elif current == section and stripped.startswith(f"{key} ="):
            lines[n] = f"{key} = {value}"
            path.write_text("\n".join(lines) + "\n")
            return
    raise KeyError(f"{key!r} not found in [{section}] of {path}")


def build(root: Path, expiry_blocks: int = keys.DEFAULT_EXPIRY_BLOCKS) -> None:
    """Create the whole local network from scratch in `root` (deleted first):
      1. cometbft testnet: node folders, validator keys, a genesis with 4 validators (+1 observer)
      2. set each node's ports and peers
      3. generate the bank keys and put the banks into genesis (identical copy on every node)
      4. write the bank directory (banks.json)
    """
    shutil.rmtree(root, ignore_errors=True)
    # Node folders with keys and a shared genesis listing the 4 validators; node4 is a non-validator.
    _command_output("cometbft", "testnet", "--v", str(VALIDATORS), "--n", str(OBSERVERS), "--o", str(root))
    node_ids = [_command_output("cometbft", "show-node-id", "--home", str(node_home(root, i))) for i in range(NODES)]

    for i in range(NODES):
        p2p, rpc, app = ports(i)
        peers = ",".join(f"{node_ids[j]}@127.0.0.1:{ports(j)[0]}" for j in range(NODES) if j != i)
        cfg = node_home(root, i) / "config" / "config.toml"
        set_toml(cfg, "", "moniker", f'"node{i}"')
        set_toml(cfg, "", "proxy_app", f'"tcp://127.0.0.1:{app}"')
        set_toml(cfg, "rpc", "laddr", f'"tcp://127.0.0.1:{rpc}"')
        set_toml(cfg, "p2p", "laddr", f'"tcp://127.0.0.1:{p2p}"')
        set_toml(cfg, "p2p", "persistent_peers", f'"{peers}"')
        set_toml(cfg, "p2p", "allow_duplicate_ip", "true")  # all nodes share 127.0.0.1
        set_toml(cfg, "p2p", "addr_book_strict", "false")   # accept local, non-routable addresses

    # Bank keys + app_state, written once; then the identical genesis is copied to every node.
    banks = [keys.generate(bank_id) for bank_id in BANKS]
    for b in banks:
        keys.save(b, root / "keys")
    genesis = node_home(root, 0) / "config" / "genesis.json"
    keys.write_genesis(genesis, keys.app_state(banks, keys.INITIAL_BALANCE, expiry_blocks))
    for i in range(1, NODES):
        shutil.copy(genesis, node_home(root, i) / "config" / "genesis.json")
    save_directory(root / "banks.json", {bank_id: bank_url(i) for i, bank_id in enumerate(BANKS)})


# ---------- running ----------

class Net:
    """A built network's processes: start, crash and restart them one by one; plus the requests
    the fault scenarios and the load generator make to the nodes and banks."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._http = httpx.Client(timeout=30)
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        (root / "logs").mkdir(parents=True, exist_ok=True)

    def _command(self, name: str) -> list[str]:
        """How each process is started: app{i}, node{i} or bank{i}."""
        kind, i = name[:-1], int(name[-1])
        match kind:
            case "app":
                return [sys.executable, "-m", "dswift.chain.abci", "--port", str(ports(i)[2])]
            case "node":
                return ["cometbft", "node", "--home", str(node_home(self.root, i))]
            case "bank":
                return [sys.executable, "-m", "dswift.bank.service", "--bank", BANKS[i],
                        "--port", str(BANK_PORT + i), "--rpc", rpc_url(i),
                        "--keys", str(self.root / "keys"), "--directory", str(self.root / "banks.json"),
                        "--db", str(self.root / "banks" / f"{BANKS[i]}.sqlite")]
            case _:
                raise ValueError(f"unknown process {name!r}")

    def _ready(self, name: str) -> bool:
        """Is the process serving yet? app: accepts TCP; node: RPC answers; bank: API answers."""
        kind, i = name[:-1], int(name[-1])
        try:
            match kind:
                case "app":
                    return _port_open(ports(i)[2])
                case "node":
                    return self._http.get(f"{rpc_url(i)}/status").status_code == 200
                case _:
                    return self._http.get(f"{bank_url(i)}/accounts").status_code == 200
        except httpx.HTTPError:
            return False

    def start(self, *names: str) -> None:
        """Start processes in order, each once the previous one is serving. Logs are appended,
        so a restarted process continues its old log."""
        for name in names:
            with (self.root / "logs" / f"{name}.log").open("ab") as log:
                proc = subprocess.Popen(self._command(name), stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True)  # Ctrl+C reaches only this process
            self._procs[name] = proc
            deadline = time.monotonic() + 30
            while not self._ready(name):
                if proc.poll() is not None:
                    raise NetError(f"{name} exited at startup; see {self.root}/logs/{name}.log")
                if time.monotonic() > deadline:
                    raise NetError(f"{name} not serving after 30 s")
                time.sleep(POLL)

    def crash(self, *names: str) -> None:
        """SIGKILL: no shutdown code runs, as if the machine lost power."""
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
        self.start(*(f"app{i}" for i in range(NODES)))
        self.start(*(f"node{i}" for i in range(NODES)))
        wait_for("first blocks", lambda: self.height(0) >= 2, 30)
        self.start(*(f"bank{i}" for i in range(len(BANKS))))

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
        self._http.close()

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

    # ---------- requests ----------

    def _json(self, resp: httpx.Response, what: str) -> object:
        """The JSON of a 200 response; NetError for anything else."""
        if resp.status_code != 200:
            raise NetError(f"{what}: HTTP {resp.status_code} {resp.text}")
        body: object = resp.json()
        return body

    def height(self, i: int) -> int:
        """Latest block height known to node i."""
        status = self._json(self._http.get(f"{rpc_url(i)}/status"), f"status of node{i}")
        return int(get_str(status, "result", "sync_info", "latest_block_height"))

    def app_state(self, i: int) -> tuple[int, str]:
        """(height, app hash) of node i's app: the app's own view of its state."""
        info = self._json(self._http.get(f"{rpc_url(i)}/abci_info"), f"abci_info of node{i}")
        return (int(get_str(info, "result", "response", "last_block_height")),
                get_str(info, "result", "response", "last_block_app_hash"))

    def open_account(self, bank: int, owner: str, deposit: int) -> str:
        resp = self._http.post(f"{bank_url(bank)}/accounts", json={"owner": owner, "deposit": deposit})
        return get_str(self._json(resp, f"open account at {BANKS[bank]}"), "account_id")

    def balance(self, bank: int, account: str) -> int:
        resp = self._http.get(f"{bank_url(bank)}/accounts/{account}")
        return get_int(self._json(resp, f"balance of {account}"), "balance")

    def accounts(self, bank: int) -> list[object]:
        """All of a bank's accounts, as its API returns them."""
        return get_list(self._json(self._http.get(f"{bank_url(bank)}/accounts"), f"accounts of {BANKS[bank]}"))

    def payments(self, bank: int) -> list[object]:
        """All of a bank's private payments, as its API returns them."""
        return get_list(self._json(self._http.get(f"{bank_url(bank)}/payments"), f"payments of {BANKS[bank]}"))

    def pay(self, bank: int, from_account: str, to_bank: int, to_account: str, amount: int) -> tuple[str, str]:
        """A private payment. Returns (UETR, status right after the request)."""
        resp = self._http.post(f"{bank_url(bank)}/payments",
                               json=payment_request(from_account, to_bank, to_account, amount))
        data = self._json(resp, f"payment from {BANKS[bank]}")
        return get_str(data, "payment_id"), get_str(data, "status")

    def status(self, bank: int, uetr: str) -> str | None:
        """A payment's status at one bank, or None if that bank has no record of it."""
        resp = self._http.get(f"{bank_url(bank)}/payments/{uetr}")
        if resp.status_code == 404:
            return None
        return get_str(self._json(resp, f"status of {uetr}"), "status")


def run(root: Path) -> None:
    """Start the network built in `root` and keep it running until Ctrl+C."""
    check_ports_free()
    net = Net(root)
    try:
        net.start_all()
        print(f"running: logs in {root / 'logs'}, Ctrl+C to stop", flush=True)
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        net.stop_all()


def main() -> None:
    """Command line entry point (dswift-localnet): `build` or `run`."""
    parser = argparse.ArgumentParser(description="the local dswift network")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="create the network (deletes the old one)")
    b.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="network folder")
    b.add_argument("--expiry-blocks", type=int, default=keys.DEFAULT_EXPIRY_BLOCKS,
                   help="blocks until an unanswered private payment expires")
    r = sub.add_parser("run", help="start every process; Ctrl+C stops them")
    r.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="network folder")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    command: str = args.command
    root: Path = args.root
    try:
        if command == "build":
            expiry_blocks: int = args.expiry_blocks
            build(root, expiry_blocks)
            for i in range(NODES):
                p2p, rpc, app = ports(i)
                role = f"validator ({BANKS[i]})" if i < VALIDATORS else "observer"
                print(f"node{i}: {role:18} rpc {rpc}  app {app}  p2p {p2p}")
        else:
            run(root)
    except NetError as e:
        raise SystemExit(str(e)) from e


if __name__ == "__main__":
    main()
