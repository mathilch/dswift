"""Audit cost: tree build time, proof size and size of the root transaction.

  uv run python scripts/audit_bench.py     # writes results/audit-bench.json

Builds the tree on one core (build_audit runs in the calling thread), for 1,000, 10,000
and 100,000 accounts with random balances, and records which machine it ran on.
"""
import json
import os
import platform
import random
import time
from pathlib import Path

from dswift.core import curve, pedersen
from dswift.core.liabilities import build_audit, proof_to_json, prove, verify
from dswift.core.tx import PostAuditRoot, encode_body, encode_tx

SIZES = (1_000, 10_000, 100_000)
SIGNATURE_LEN = 64   # Ed25519
CHECK_RUNS = 1_000   # repetitions of the chain's check, to time it in milliseconds
OUT = Path("results/audit-bench.json")


def cpu_model() -> str:
    """CPU model from /proc/cpuinfo on Linux, else what the platform reports."""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def main() -> None:
    rng = random.Random(1)
    rows: list[dict[str, object]] = []
    for n in SIZES:
        balances = {f"BANKA-{i:06d}": rng.randrange(0, 10_000_000) for i in range(n)}

        start = time.perf_counter()
        audit = build_audit(balances)
        build_s = time.perf_counter() - start

        root = audit.root
        proof = prove(audit, next(iter(balances)))
        verify(proof, root)  # the proof must check out, or the numbers mean nothing
        proof_bytes = len(json.dumps(proof_to_json(proof)).encode())

        post = PostAuditRoot(root_hash=root.root_hash, commitment=root.commitment, total=root.total,
                             blinding=curve.scalar_bytes(root.blinding))
        tx_bytes = len(encode_tx(encode_body("BANKA", 1, post), bytes(SIGNATURE_LEN)))

        start = time.perf_counter()
        for _ in range(CHECK_RUNS):  # what the chain checks: the total opens the root commitment
            if pedersen.commit(root.total, root.blinding) != root.commitment:
                raise SystemExit("the root does not open to its total")
        check_ms = (time.perf_counter() - start) / CHECK_RUNS * 1000

        rows.append({"accounts": n, "leaves": len(audit.levels[0]), "levels": len(proof.path),
                     "build_s": round(build_s, 2), "proof_bytes": proof_bytes,
                     "tx_bytes": tx_bytes, "chain_check_ms": round(check_ms, 3)})
        print(f"{n:>7} accounts: build {build_s:6.2f} s, proof {proof_bytes} B, "
              f"tx {tx_bytes} B, chain check {check_ms:.3f} ms", flush=True)

    machine = {"cpu": cpu_model(), "logical_cpus": os.cpu_count(), "os": platform.platform(),
               "python": platform.python_version()}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"machine": machine, "results": rows}, indent=2) + "\n")
    print(f"machine: {machine['cpu']}, {machine['logical_cpus']} logical CPUs; written to {OUT}")


if __name__ == "__main__":
    main()
