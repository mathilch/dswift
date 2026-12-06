"""Create a local dswift network: 4 validator nodes (one per bank) + 1 observer node.

Run from the project root:  uv run dswift-localnet [--out localnet] [--expiry-blocks 60]
Node i uses ports p2p 26656+10i, rpc 26657+10i, app 26658+10i. The last node is the observer.
"""
import argparse
import json
import shutil
import subprocess
from pathlib import Path

from dswift.core import keys

DEFAULT_ROOT = Path("localnet")
BANK_PORT = 8000  # bank i's service listens on BANK_PORT + i (see run_localnet.sh)
VALIDATORS = 4
OBSERVERS = 1
NODES = VALIDATORS + OBSERVERS
CHAIN_ID = "dswift-local"


def ports(i: int) -> tuple[int, int, int]:
    """(p2p, rpc, app) ports of node i."""
    base = 26656 + 10 * i
    return base, base + 1, base + 2


def node_home(root: Path, i: int) -> Path:
    """Folder of node i (its config, keys and data)."""
    return root / f"node{i}"

def run(*cmd: str) -> str:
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
    run("cometbft", "testnet", "--v", str(VALIDATORS), "--n", str(OBSERVERS), "--o", str(root))
    node_ids = [run("cometbft", "show-node-id", "--home", str(node_home(root, i))) for i in range(NODES)]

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
    banks = [keys.generate(bank_id) for bank_id in keys.bank_ids(VALIDATORS)]
    for b in banks:
        keys.save(b, root / "keys")
    genesis = node_home(root, 0) / "config" / "genesis.json"
    keys.write_genesis(genesis, keys.app_state(banks, keys.INITIAL_BALANCE, expiry_blocks))
    for i in range(1, NODES):
        shutil.copy(genesis, node_home(root, i) / "config" / "genesis.json")

    # Bank directory: where each bank's service listens. Off-chain addressing, like a SWIFT directory.
    directory = {b.bank_id: f"http://127.0.0.1:{BANK_PORT + i}" for i, b in enumerate(banks)}
    (root / "banks.json").write_text(json.dumps(directory, indent=2))

    for i in range(NODES):
        p2p, rpc, app = ports(i)
        role = f"validator ({banks[i].bank_id})" if i < VALIDATORS else "observer"
        print(f"node{i}: {role:18} rpc {rpc}  app {app}  p2p {p2p}")


def main() -> None:
    """Command line entry point (dswift-localnet)."""
    parser = argparse.ArgumentParser(description="create a local dswift network (deletes the old one)")
    parser.add_argument("--out", type=Path, default=DEFAULT_ROOT, help="network folder")
    parser.add_argument("--expiry-blocks", type=int, default=keys.DEFAULT_EXPIRY_BLOCKS,
                        help="blocks until an unanswered private payment expires")
    args = parser.parse_args()
    out: Path = args.out
    expiry_blocks: int = args.expiry_blocks
    build(out, expiry_blocks)


if __name__ == "__main__":
    main()
