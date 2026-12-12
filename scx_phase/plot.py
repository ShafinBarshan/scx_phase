#!/usr/bin/env python3
"""Summarize real measurements and draw one line per workload scenario."""
import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

METRICS = {'p99_ms':'HTTP p99 latency (ms)', 'requests_s':'HTTP requests/s',
           'batch_mib_s':'Compression throughput (input MiB/s)',
           'socket_errors':'Socket errors', 'http_errors':'HTTP errors',
           'system_memory_grants':'System-wide 40 ms slice grants per trial',
           'system_boosts':'System-wide boosted enqueues per trial'}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row['scenario'],int(row['value'])].append(row)
    result = []
    for (scenario,value), group in sorted(groups.items()):
        out = dict(scenario=scenario,value=value,n=len(group),
                   min_worker_jobs=min(int(r['min_worker_jobs']) for r in group),
                   min_requests=min(int(r['requests']) for r in group))
        for key in METRICS:
            data = [float(r[key]) for r in group]
            out[key] = mean(data)
            out[key+'_sd'] = stdev(data) if len(data)>1 else 0
        result.append(out)
    return result


def main(study, xlabel, extra=()):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    p = argparse.ArgumentParser(description=f'Plot {study} experiment')
    p.add_argument('results', nargs='?', type=Path, default=Path('results')/study)
    p.add_argument('--out', type=Path, default=Path('analysis')/study)
    args = p.parse_args()
    manifest = json.loads((args.results/'manifest.json').read_text())
    if manifest['study'] != study: p.error('Wrong results directory for this experiment')
    with (args.results/'trials.csv').open() as f: rows=list(csv.DictReader(f))
    if len(rows) != len(manifest['plan']): p.error('Incomplete sweep; do not select parameters')
    data = summarize(rows)
    args.out.mkdir(parents=True,exist_ok=True)
    with (args.out/'summary.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=data[0].keys()); w.writeheader(); w.writerows(data)
    for key in ('p99_ms','requests_s','batch_mib_s',*extra):
        fig, ax = plt.subplots(figsize=(6.5,4))
        for scenario in sorted({r['scenario'] for r in data}):
            group=[r for r in data if r['scenario']==scenario]
            ax.errorbar([r['value'] for r in group],[r[key] for r in group],
                        yerr=[r[key+'_sd'] for r in group],marker='o',capsize=3,label=scenario)
        if study=='faults': ax.set_xscale('log')
        ax.set(xlabel=xlabel,ylabel=METRICS[key]); ax.grid(alpha=.25); ax.legend()
        fig.tight_layout()
        for ext in ('png','pdf'): fig.savefig(args.out/f'{key}.{ext}',dpi=180)
        plt.close(fig)
    print(f'Summary and plots: {args.out}; error bars are sample SD (0 for a single trial).')
    if any(r['min_worker_jobs']<3 or r['min_requests']<100 for r in data):
        print('WARNING: small samples; do not overinterpret the plots.')
    if any(r['socket_errors'] or r['http_errors'] for r in data):
        print('WARNING: request errors occurred; inspect summary.csv before choosing a candidate.')
