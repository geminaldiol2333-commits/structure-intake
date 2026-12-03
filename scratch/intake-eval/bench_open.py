# -*- coding: utf-8 -*-
"""Time the CPU part of opening a PDF in the extraction window.

Measures ink boxes (boxes.page_structures) and the 1.15 preview raster for
pages that have boxes. Does not load MolNexTR, ChemDraw, CUDA, or a window.
On a machine that has those, set STRUCTURE_INTAKE_TRACE=1 before opening the
window; app.py appends one JSON line per step to scratch/intake-v0.1/jobs/trace.jsonl
(gitignored). That file is the place to read model_load, molnextr, chemdraw,
page, and task. This script does not write it.

    python scratch/intake-eval/bench_open.py
    python scratch/intake-eval/bench_open.py --reps 5
"""
from __future__ import annotations

import argparse
import hashlib
import os
import statistics
import sys
import time

import fitz
from PIL import Image

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "..", "intake-v0.1"))
import boxes  # noqa: E402

SAMPLES = os.path.join(ROOT, "..", "intake-prototypes", "samples")
FILES = (
    "bjoc-19-142.pdf",
    "plos-candidate.pdf",
    "bjoc-20-100.pdf",
)
PREVIEW_SCALE = 1.15


def digest(found):
    rows = []
    for item in found:
        rows.append((
            tuple(item["box"]),
            tuple(item["ink_box"]),
            tuple(item["touch"]),
            tuple(sorted((key, round(float(val), 6) if isinstance(val, float) else val)
                         for key, val in item["features"].items())),
            item["crop"].shape,
            hashlib.sha256(item["crop"].tobytes()).hexdigest(),
        ))
    return rows


def preview(page, dest):
    pix = page.get_pixmap(matrix=fitz.Matrix(PREVIEW_SCALE, PREVIEW_SCALE), alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    image.save(dest)
    return pix.width, pix.height


def pass_times(path, dest_dir):
    doc = fitz.open(path)
    ink = []
    kept = []
    preview_s = 0.0
    t0 = time.perf_counter()
    try:
        for page in doc:
            t1 = time.perf_counter()
            found = boxes.page_structures(page, pad_pt=2.0)
            ink_s = time.perf_counter() - t1
            prev_s = 0.0
            if found:
                dest = os.path.join(dest_dir, f"p{page.number + 1}.png")
                t2 = time.perf_counter()
                preview(page, dest)
                prev_s = time.perf_counter() - t2
                preview_s += prev_s
            ink.append((page.number + 1, ink_s, prev_s, len(found), sum(1 for item in found if item["touch"])))
            kept.append(found)
    finally:
        doc.close()
    elapsed = time.perf_counter() - t0
    return elapsed, preview_s, ink, [digest(found) for found in kept]


def summarize(name, totals):
    med = statistics.median(totals)
    print(f"{name} n={len(totals)} median {med:.3f}s  min {min(totals):.3f}s  "
          f"max {max(totals):.3f}s  pstdev {statistics.pstdev(totals):.3f}s  "
          f"runs {' '.join(f'{t:.3f}' for t in totals)}")
    return med


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--out", default=os.path.join(ROOT, "out", "bench_open"))
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    print("CPU only. Warmup is one structures pass of page 1 and is not in the numbers.")
    print("Each run is a fresh fitz open, then every page: ink boxes, and a 1.15 preview when the page has boxes.")
    print("Hot means the warmup already ran in this process. Cold process start is not included.")
    for filename in FILES:
        path = os.path.join(SAMPLES, filename)
        doc = fitz.open(path)
        boxes.page_structures(doc[0], pad_pt=2.0)
        doc.close()
        totals = []
        preview_totals = []
        last = None
        first_digest = None
        for _ in range(args.reps):
            total, preview_s, ink, digests = pass_times(path, args.out)
            totals.append(total)
            preview_totals.append(preview_s)
            if first_digest is None:
                first_digest = digests
            elif digests != first_digest:
                raise SystemExit(f"{filename} boxes or crops changed between runs")
            last = ink
        summarize(filename, totals)
        print(f"  preview included in those totals: median {statistics.median(preview_totals):.3f}s")
        print(f"  per page on the last run (ink + preview):")
        first = None
        structures = 0
        for number, ink_s, prev_s, count, pending in last:
            structures += count
            if count and first is None:
                first = ink_s + prev_s
            if count or ink_s == max(row[1] for row in last):
                print(f"    p{number:<2} ink {ink_s:.3f}s preview {prev_s:.3f}s structures {count} pending {pending}")
        print(f"  structures {structures}; first page that has any, ink+preview on the last run "
              f"{first if first is not None else 0:.3f}s")
    print()
    print("Not measured: MolNexTR load, MolNexTR forward, ChemDraw, clipboard, pywebview.")


if __name__ == "__main__":
    main()
