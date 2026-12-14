"""The dswift network on remote servers: each server runs one bank (validator node, ABCI app and
bank service); the observer node and the load generator run on this machine.

  uv run dswift-remote check     can the servers run it? limits, tools, internet, open ports, clocks

Servers are reached with ssh, by their aliases in ~/.ssh/config (HOSTS); host i runs bank i.
"""
import argparse
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from dswift.tools.localnet import BANKS

HOSTS = ("fint-ny", "fint-la", "fint-sa", "fint-sg")
PORTS = (26656, 8000)  # CometBFT p2p and the bank service: the servers and this machine must reach both
LISTEN_S = 60          # how long the check's test listeners stay up

# Facts about one server, as key=value lines. Only python3 is assumed to be installed.
_FACTS = r"""
cg() { cat "/sys/fs/cgroup/$1" 2>/dev/null || echo "?"; }
echo "hostname=$(hostname)"
echo "arch=$(uname -m)"
echo "my_ip_seen_by_server=${SSH_CLIENT%% *}"
echo "cpus=$(nproc)"
echo "cpu_max=$(cg cpu.max)"
echo "mem_max=$(cg memory.max)"
echo "swap_max=$(cg memory.swap.max)"
echo "mem_used_mb=$(free -m | awk '/^Mem:/ {print $3}')"
echo "swap_used_mb=$(free -m | awk '/^Swap:/ {print $3}')"
echo "disk_free=$(df -h "$HOME" | awk 'NR == 2 {print $4}')"
echo "biggest=$(ps -eo rss=,comm= --sort=-rss | head -3 | awk '{printf "%s %dMB, ", $2, $1 / 1024}')"
echo "python=$(python3 --version 2>&1)"
echo "uv=$(command -v uv || ls "$HOME/.local/bin/uv" 2>/dev/null || echo missing)"
echo "cometbft=$(command -v cometbft || ls "$HOME/.local/bin/cometbft" 2>/dev/null || echo missing)"
echo "ports_in_use=$(ss -ltnH 2>/dev/null | awk '{print $4}' | grep -E ':(26656|26657|26658|8000)$' | tr '\n' ' ')"
echo "ntp_synced=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo '?')"
python3 - <<'EOF'
import urllib.request
for name, url in (("public_ip", "https://api.ipify.org"), ("github", "https://github.com"),
                  ("pypi", "https://pypi.org/simple/")):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            print(f"{name}={r.read().decode() if name == 'public_ip' else r.status}")
    except Exception as e:
        print(f"{name}=no ({type(e).__name__})")
EOF
echo "time=$(date +%s.%N)"
"""

# Test listeners on PORTS for LISTEN_S seconds, detached so ssh returns; reports ports it couldn't bind.
_LISTEN = rf"""
for port in {' '.join(map(str, PORTS))}; do
  setsid nohup timeout {LISTEN_S} python3 -c "
import socket
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('0.0.0.0', $port)); s.listen()
while True: s.accept()[0].close()" >/dev/null 2>"/tmp/dswift-listen-$port.err" &
done
sleep 1
for port in {' '.join(map(str, PORTS))}; do
  [ -s "/tmp/dswift-listen-$port.err" ] && echo "cannot listen on $port: $(tail -1 /tmp/dswift-listen-$port.err)"
done
true
"""


class RemoteError(Exception):
    """An ssh command failed."""


def ssh(host: str, script: str, timeout: float = 60) -> str:
    """Run a bash script on `host`; its output. RemoteError if ssh or the script fails."""
    try:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "bash -s"],
                              input=script, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise RemoteError(f"{host}: no answer within {timeout:.0f} s") from e
    if done.returncode != 0:
        raise RemoteError(f"{host}: exit {done.returncode}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def _probe_script(targets: list[tuple[str, int]]) -> str:
    """Python run on a server (or here): try a TCP connection to every target, print one line each."""
    return f"""python3 - <<'EOF'
import socket
for host, port in {targets!r}:
    try:
        socket.create_connection((host, port), timeout=3).close()
        print(f"{{host}}:{{port}}=ok")
    except OSError as e:
        print(f"{{host}}:{{port}}={{type(e).__name__}}")
EOF
"""


def _parse(output: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


@dataclass(frozen=True)
class Facts:
    host: str
    values: dict[str, str]
    clock_offset: float  # server clock minus ours, seconds (rough: within +- half the ssh round trip)
    clock_error: float


def _facts(host: str) -> Facts:
    start = time.time()
    values = _parse(ssh(host, _FACTS))
    end = time.time()
    remote = float(values.get("time", "nan"))
    return Facts(host, values, remote - (start + end) / 2, (end - start) / 2)


def _ssh_address(host: str) -> str:
    """The address and port ssh uses for `host` (from ~/.ssh/config)."""
    out = subprocess.run(["ssh", "-G", host], capture_output=True, text=True, check=False).stdout
    config = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    return f"{config.get('hostname', '?')}:{config.get('port', '?')}"


def _listen(host: str) -> str:
    return ssh(host, _LISTEN)


def check(hosts: tuple[str, ...]) -> None:
    """Gather facts from every server, then test the ports between them and from here."""
    with ThreadPoolExecutor(len(hosts)) as pool:
        facts = list(pool.map(_facts, hosts))
    for f in facts:
        bank = BANKS[hosts.index(f.host)]
        print(f"\n== {f.host} ({bank}), ssh {_ssh_address(f.host)}")
        for key, value in f.values.items():
            if key != "time":
                print(f"  {key:22} {value}")
        print(f"  {'clock_offset':22} {f.clock_offset:+.2f} s (+- {f.clock_error:.2f})")

    ips = {f.host: f.values.get("public_ip", "?") for f in facts}
    if any(not ip[0].isdigit() for ip in ips.values()):
        print("\nsome servers don't know their public IP (no outbound internet?); skipping the port test")
        return
    with ThreadPoolExecutor(len(hosts)) as pool:
        for host, out in zip(hosts, pool.map(_listen, hosts), strict=True):
            if out.strip():
                print(f"{host}: {out.strip()}")

    def probe(host: str) -> dict[str, str]:
        targets = [(ips[h], port) for h in hosts if h != host for port in PORTS]
        return _parse(ssh(host, _probe_script(targets)))

    with ThreadPoolExecutor(len(hosts)) as pool:
        results = dict(zip(hosts, pool.map(probe, hosts), strict=True))
    local = subprocess.run(["bash", "-s"], input=_probe_script([(ips[h], p) for h in hosts for p in PORTS]),
                           capture_output=True, text=True, check=False).stdout
    results["this PC"] = _parse(local)

    print(f"\nports {'/'.join(map(str, PORTS))} reachable? (row connects to column)")
    print(f"  {'':10}" + "".join(f"{h:>14}" for h in hosts))
    for source, seen in results.items():
        cells = ["-" if source == h else "/".join(seen.get(f"{ips[h]}:{p}", "?") for p in PORTS) for h in hosts]
        print(f"  {source:10}" + "".join(f"{c:>14}" for c in cells))


def main() -> None:
    """Command line entry point (dswift-remote)."""
    parser = argparse.ArgumentParser(description="the dswift network on remote servers")
    parser.add_argument("--hosts", default=",".join(HOSTS), help="ssh aliases, one per bank, in bank order")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="can the servers run it? limits, tools, internet, open ports, clocks")
    args = parser.parse_args()
    hosts = tuple(str(args.hosts).split(","))
    if len(hosts) != len(BANKS):
        raise SystemExit(f"need {len(BANKS)} hosts, one per bank")
    try:
        check(hosts)
    except RemoteError as e:
        raise SystemExit(str(e)) from e


if __name__ == "__main__":
    main()
