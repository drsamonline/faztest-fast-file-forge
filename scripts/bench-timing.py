#!/usr/bin/env python3
"""bench-timing.py — how long each codec takes, with enough runs to tell a result from noise.

WHY THIS EXISTS, AND WHY IT IS NOT bench.py. `bench.py` answers "how big is the archive", and
it does that carefully: every stream is decoded and compared byte for byte before its size is
recorded. Its timing column is a **single wall-clock run per cell**, which is enough to say
"faztest -q5 is three times faster than xz" and not enough to say anything about a 3% gap. A
single measurement cannot distinguish a real difference from one noisy second on a shared core.

This harness measures **time only** and delegates every size claim to `bench.py` and
`docs/FINDINGS.md`. It runs each command N times through hyperfine, which warms up first,
reports mean and standard deviation, and flags outliers — so a row either has a defensible
number or it has a standard deviation that says the row is not worth quoting.

    python scripts/bench-timing.py --corpus corpus/ --runs 5 --out timing.md
    python scripts/bench-timing.py --corpus corpus/dickens --codecs faztest-q5,zstd-19

Requires hyperfine on PATH (one static binary) and node (faztest is node:zlib). A codec whose
binary is missing is reported as SKIPPED, never silently dropped and never estimated.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAZ = ROOT / "public" / "faztest.mjs"


def corpus_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def commands(corpus: Path, outdir: Path, codecs: list[str]) -> list[tuple[str, str, Path]]:
    """(label, shell command, archive path) for each requested codec."""
    src = str(corpus)
    plan: list[tuple[str, str, Path]] = []
    for codec in codecs:
        out = outdir / f"{codec}.out"
        if codec.startswith("faztest-"):
            q = codec.split("-", 1)[1]
            # faztest's own CLI is `compress <src> -q <n> -o <out> -f` (bench.py calls it the
            # same way); `-f` because hyperfine re-runs the command and the output exists
            # after the first pass.
            plan.append((codec,
                         f"node {FAZ} compress {src} -q {q.lstrip('q')} -o {out} -f",
                         out))
        elif codec.startswith("zstd-"):
            lvl = codec.split("-", 1)[1]
            plan.append((codec, f"zstd -q -{lvl} -f -o {out} {src}", out))
        elif codec.startswith("gzip-"):
            lvl = codec.split("-", 1)[1]
            plan.append((codec, f"sh -c 'gzip -{lvl} -c {src} > {out}'", out))
        elif codec.startswith("xz-"):
            lvl = codec.split("-", 1)[1]
            plan.append((codec, f"sh -c 'xz -{lvl} -c {src} > {out}'", out))
        elif codec.startswith("crabz-"):
            # crabz is the multi-threaded reference; it needs a Rust toolchain to build, so it
            # is listed and reported as SKIPPED rather than quietly left out.
            lvl = codec.split("-", 1)[1]
            plan.append((codec, f"crabz -p {lvl} {src} -o {out}", out))
        else:
            raise SystemExit(f"unknown codec: {codec}")
    return plan


def need(binary: str) -> bool:
    return shutil.which(binary) is not None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Timing bench with runs, warmup and stddev.")
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--codecs", default="faztest-q5,faztest-q9,zstd-19,gzip-9,xz-9,crabz-0")
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)

    corpus = Path(a.corpus).resolve()
    if not corpus.exists():
        print(f"corpus not found: {corpus}", file=sys.stderr)
        return 2
    if not need("hyperfine"):
        print("hyperfine is not on PATH — one static binary from github.com/sharkdp/hyperfine",
              file=sys.stderr)
        return 3

    size = corpus_bytes(corpus)
    mb = size / 1e6
    outdir = Path(tempfile.mkdtemp(prefix="faz-timing-"))
    rows, skipped = [], []

    for label, cmd, out in commands(corpus, outdir, [c.strip() for c in a.codecs.split(",") if c.strip()]):
        tool = cmd.split()[0]
        if tool not in ("node", "sh") and not need(tool):
            skipped.append((label, f"{tool} not on PATH"))
            continue
        if label.startswith("faztest") and not FAZ.exists():
            skipped.append((label, "public/faztest.mjs missing"))
            continue
        res = outdir / f"{label}.json"
        p = subprocess.run(
            ["hyperfine", "--warmup", str(a.warmup), "--runs", str(a.runs),
             "--export-json", str(res), "--style", "none", cmd],
            capture_output=True, text=True)
        if p.returncode != 0 or not res.exists():
            skipped.append((label, (p.stderr or p.stdout).strip().splitlines()[-1][:80]))
            continue
        data = json.loads(res.read_text())["results"][0]
        mean = data["mean"]
        sd = data.get("stddev") or 0.0
        packed = out.stat().st_size if out.exists() else 0
        rows.append({
            "codec": label,
            "mean_s": mean,
            "sd_s": sd,
            "mb_s": mb / mean if mean else 0.0,
            "cv_pct": (sd / mean * 100) if mean else 0.0,
            "bytes": packed,
            "ratio": (packed / size * 100) if packed and size else 0.0,
        })

    lines = ["| codec | mean s | ±1 sd | MB/s | sd/mean | archive % of raw |",
             "|---|---:|---:|---:|---:|---:|"]
    for r in sorted(rows, key=lambda r: r["mean_s"]):
        lines.append(f"| {r['codec']} | {r['mean_s']:.2f} | ±{r['sd_s']:.2f} | "
                     f"{r['mb_s']:.2f} | {r['cv_pct']:.1f}% | {r['ratio']:.2f}% |")
    for label, why in skipped:
        lines.append(f"| {label} | SKIPPED | — | — | — | {why} |")

    header = (f"corpus {size:,} bytes · {a.runs} runs + {a.warmup} warmup · "
              f"hyperfine {subprocess.run(['hyperfine','--version'],capture_output=True,text=True).stdout.strip().split()[-1]}")
    text = "\n".join([header, ""] + lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"wrote {a.out}")
    shutil.rmtree(outdir, ignore_errors=True)
    return 0 if rows else 1


if __name__ == "__main__":
    sys.exit(main())
