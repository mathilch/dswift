"""Figures for the report, from the load sweep (results/load-<kind>-r<rate>-s<seed>.json).

  uv run --with matplotlib python scripts/plots.py [results dir]

Writes results/figures/{latency,throughput,cpu,blocks}.pdf (and .png previews). Each point is the
mean over the seeds at that rate; the bars span the lowest and the highest seed.
"""
import json
import statistics
import sys
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

import matplotlib as mpl
import matplotlib.pyplot as plt
from matplotlib.axes import Axes

type Summary = dict[str, object]
type Getter = Callable[[Summary], float]

COLOR = {"private": "#257de0", "public": "#f47230"}  # categorical slots 1 and 2
MARKER = {"private": "o", "public": "s"}
NEUTRAL, TEXT, MUTED, GRID = "#8c8c8c", "#191919", "#666666", "#e6e6e6"

mpl.rcParams.update({
    "font.size": 9, "axes.labelsize": 9, "xtick.labelsize": 8, "ytick.labelsize": 8,
    "text.color": TEXT, "axes.labelcolor": TEXT, "xtick.color": MUTED, "ytick.color": MUTED,
    "axes.edgecolor": MUTED, "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6, "axes.axisbelow": True,
    "lines.linewidth": 1.5, "lines.markersize": 5, "pdf.fonttype": 42,
})


def load(results: Path) -> dict[str, dict[float, list[Summary]]]:
    """kind -> rate -> the seeds' summaries."""
    runs: dict[str, dict[float, list[Summary]]] = defaultdict(lambda: defaultdict(list))
    for path in sorted(results.glob("load-*-s*.json")):
        summary: Summary = json.loads(path.read_text())
        config = summary["config"]
        assert isinstance(config, dict)
        runs[str(config["kind"])][float(config["rate"])].append(summary)
    return runs


def num(summary: Summary, *path: str) -> float:
    value: object = summary
    for key in path:
        assert isinstance(value, dict)
        value = value[key]
    assert isinstance(value, int | float)
    return float(value)


def cpu(prefix: str) -> Getter:
    """The busiest process whose name starts with `prefix` (bank0..3, node0..4)."""
    def get(summary: Summary) -> float:
        usage = summary["cpu_while_sending"]
        assert isinstance(usage, dict)
        return max(float(v) for k, v in usage.items() if str(k).startswith(prefix))
    return get


def series(by_rate: dict[float, list[Summary]], y: Getter, x: Getter | None = None
           ) -> tuple[list[float], list[float], list[float], list[float]]:
    """x, mean y, and how far the lowest/highest seed lie below/above the mean."""
    xs, means, below, above = [], [], [], []
    for rate in sorted(by_rate):
        values = [y(s) for s in by_rate[rate]]
        mean = statistics.mean(values)
        xs.append(statistics.mean(x(s) for s in by_rate[rate]) if x else rate)
        means.append(mean)
        below.append(mean - min(values))
        above.append(max(values) - mean)
    return xs, means, below, above


def plot(ax: Axes, by_rate: dict[float, list[Summary]], y: Getter, color: str, marker: str,
         label: str, dashed: bool = False, x: Getter | None = None) -> None:
    """One line with seed-range bars, named at its right end."""
    xs, means, below, above = series(by_rate, y, x)
    ax.errorbar(xs, means, yerr=[below, above], color=color, marker=marker, linestyle="--" if dashed else "-",
                markerfacecolor="white" if dashed else color, capsize=2, elinewidth=0.8)
    ax.annotate(label, (xs[-1], means[-1]), xytext=(6, 0), textcoords="offset points", va="center",
                fontsize=8, color=TEXT)


def finish(fig: plt.Figure, ax: Axes, out: Path, name: str, xlabel: str, ylabel: str) -> None:
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    ax.set_ylim(bottom=0)
    fig.tight_layout()
    for suffix in ("pdf", "png"):
        fig.savefig(out / f"{name}.{suffix}", dpi=200)
    plt.close(fig)


def main() -> None:
    results = Path(sys.argv[1] if len(sys.argv) > 1 else "results")
    runs = load(results)
    out = results / "figures"
    out.mkdir(exist_ok=True)
    rate_label = "offered load (payments/s)"

    fig, ax = plt.subplots(figsize=(5.2, 3.2))
    for kind in ("private", "public"):
        for pct, dashed in (("p99", True), ("p50", False)):
            plot(ax, runs[kind], lambda s, p=pct: num(s, "latency_accept_s", p), COLOR[kind], MARKER[kind],
                 f"{kind} {pct}", dashed)
    ax.set_xlim(right=175)
    finish(fig, ax, out, "latency", rate_label, "latency until final (s)")

    fig, ax = plt.subplots(figsize=(5.2, 3.2))
    top = max(num(s, "offered_per_s") for by_rate in runs.values() for ss in by_rate.values() for s in ss)
    ax.plot([0, top], [0, top], color=NEUTRAL, linestyle=":", linewidth=1)
    ax.annotate("throughput = offered", (top * 0.55, top * 0.55), xytext=(-4, 8), textcoords="offset points",
                rotation=33, fontsize=8, color=MUTED, ha="center")
    for kind in ("private", "public"):
        plot(ax, runs[kind], lambda s: num(s, "throughput_per_s"), COLOR[kind], MARKER[kind], kind,
             x=lambda s: num(s, "offered_per_s"))
    ax.set_xlim(0, 175)
    finish(fig, ax, out, "throughput", "offered load, measured (payments/s)", "throughput (payments/s)")

    fig, ax = plt.subplots(figsize=(5.2, 3.2))
    for kind in ("private", "public"):
        plot(ax, runs[kind], cpu("bank"), COLOR[kind], MARKER[kind], f"bank ({kind})")
    plot(ax, runs["private"], cpu("node"), NEUTRAL, "^", "CometBFT node", dashed=True)
    ax.set_xlim(right=180)
    finish(fig, ax, out, "cpu", rate_label, "CPU while sending (cores)")

    fig, ax = plt.subplots(figsize=(5.2, 3.0))
    for kind in ("private", "public"):
        summaries = [s for ss in runs[kind].values() for s in ss]
        ax.scatter([num(s, "txs_per_block", "mean") for s in summaries],
                   [num(s, "block_interval_s", "p50") for s in summaries],
                   color=COLOR[kind], marker=MARKER[kind], s=22, edgecolors="white", linewidths=0.8, label=kind)
    ax.set_ylim(top=1.6)  # the full scale from 0: the interval stays flat while blocks fill up
    ax.legend(frameon=False, loc="lower right")
    finish(fig, ax, out, "blocks", "transactions per block (mean of a run)", "block interval, median (s)")
    print(f"figures in {out}")


if __name__ == "__main__":
    main()
