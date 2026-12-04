"""Render the revision-bound 1K ingestion rate sweep from raw trial summaries.

Usage: python -m benchmarks.plot_m2_curves --raw-root PATH --out-dir PATH
The SVG deliberately plots all trial points and the median; no failures are filtered.
"""

import argparse
import csv
import json
import statistics
from pathlib import Path


SERIES = {
    "M1 behavior": {50: "m2_baseline/physical_ingest_1000_r50_raised_t*",
                    100: "m2_baseline/physical_ingest_1000_r100_raised_t*"},
    "M2 set-based": {50: "m2_bulk/physical_ingest_1000_r50_t*",
                     100: "m2_bulk/physical_ingest_1000_r100_t*",
                     150: "m2_bulk/physical_ingest_1000_r150_t*",
                     200: "m2_bulk/physical_ingest_1000_r200_t*"},
}


def render(raw_root, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, rates in SERIES.items():
        for rate, pattern in rates.items():
            paths = sorted(raw_root.glob(pattern + "/workload/summary.json"))
            if len(paths) != 3:
                raise ValueError(f"need exactly three {name} {rate}/s trials; found {len(paths)}")
            for path in paths:
                summary = json.loads(path.read_text())
                verify = json.loads((path.parent / "verification.json").read_text())
                rows.append({"series": name, "offered_envelopes_per_s": rate,
                    "trial": path.parent.parent.name,
                    "request_p95_ms": summary["ingest_request"]["p95_ms"],
                    "request_p99_ms": summary["ingest_request"]["p99_ms"],
                    "arrival_delay_p95_ms": summary["ingest_schedule_delay"]["p95_ms"],
                    "offered_spans": summary["counts"]["offered_spans"],
                    "acknowledged_spans": summary["counts"]["accepted"],
                    "verified_spans": verify["acknowledged_verified_spans"],
                    "source_commit": summary["source"]["commit"],
                    "source_dirty": summary["source"]["dirty"]})
    with (out_dir / "latency_throughput.csv").open("w", newline="") as sink:
        writer = csv.DictWriter(sink, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    width, height = 840, 500
    left, top, right, bottom = 80, 54, 790, 420
    x = lambda rate: left + (rate - 40) / 170 * (right - left)
    y = lambda latency: bottom - min(latency, 120) / 120 * (bottom - top)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
             '<rect width="100%" height="100%" fill="#fff"/>',
             '<text x="80" y="28" font-family="sans-serif" font-size="20" font-weight="bold">AgentFabric 1K native ingestion: offered rate vs request p95</text>',
             '<text x="80" y="47" font-family="sans-serif" font-size="12" fill="#555">Physical PostgreSQL; three trials at each point; individual trials and median shown</text>']
    for tick in (0, 25, 50, 75, 100, 120):
        yy = y(tick)
        parts += [f'<line x1="{left}" y1="{yy:.1f}" x2="{right}" y2="{yy:.1f}" stroke="#ddd"/>',
                  f'<text x="{left-12}" y="{yy+4:.1f}" text-anchor="end" font-family="sans-serif" font-size="12">{tick}</text>']
    for tick in (50, 100, 150, 200):
        xx = x(tick)
        parts += [f'<text x="{xx:.1f}" y="{bottom+22}" text-anchor="middle" font-family="sans-serif" font-size="12">{tick}</text>']
    parts += [f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#333"/>',
              f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#333"/>',
              f'<text x="{(left+right)/2:.1f}" y="{height-25}" text-anchor="middle" font-family="sans-serif" font-size="13">Offered envelopes / second</text>',
              '<text transform="translate(22 250) rotate(-90)" text-anchor="middle" font-family="sans-serif" font-size="13">HTTP request p95 (ms)</text>',
              f'<line x1="{left}" y1="{y(50):.1f}" x2="{right}" y2="{y(50):.1f}" stroke="#bb3333" stroke-dasharray="5 4"/>']
    colors = {"M1 behavior": "#b24b42", "M2 set-based": "#136f91"}
    for name, rates in SERIES.items():
        color = colors[name]
        points = []
        for rate in rates:
            values = [row["request_p95_ms"] for row in rows if row["series"] == name and row["offered_envelopes_per_s"] == rate]
            xx, median = x(rate), statistics.median(values)
            points.append(f"{xx:.1f},{y(median):.1f}")
            for value in values:
                parts.append(f'<circle cx="{xx:.1f}" cy="{y(value):.1f}" r="3" fill="{color}" opacity=".5"/>')
            parts.append(f'<circle cx="{xx:.1f}" cy="{y(median):.1f}" r="6" fill="{color}" stroke="#fff" stroke-width="1.5"/>')
        parts.append(f'<polyline points="{" ".join(points)}" fill="none" stroke="{color}" stroke-width="2.5"/>')
    parts += ['<circle cx="575" cy="70" r="5" fill="#b24b42"/><text x="589" y="74" font-family="sans-serif" font-size="12">M1 behavior</text>',
              '<circle cx="575" cy="90" r="5" fill="#136f91"/><text x="589" y="94" font-family="sans-serif" font-size="12">M2 set-based</text>',
              '<text x="590" y="235" font-family="sans-serif" font-size="11" fill="#a22">50 ms target</text>',
              '</svg>']
    (out_dir / "latency_throughput.svg").write_text("\n".join(parts) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    render(args.raw_root, args.out_dir)
