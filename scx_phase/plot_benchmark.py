#!/usr/bin/env python3
"""Summarize measured trials and plot each workload scenario separately."""
import argparse
import csv
from pathlib import Path
from statistics import mean, stdev
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

ORDER = ['eevdf','scx_simple','scx_phase']
METRICS = {'p99_ms': 'Request p99 response time (ms)',
           'completed_requests_s': 'Completed requests/s',
           'missed_pct': 'Missed or skipped requests (%)',
           'batch_jobs_s': 'Completed batch jobs/s'}
EXTRA = ['p50_ms','batch_jobs','min_worker_jobs','batch_minor_faults','batch_major_faults',
         'batch_voluntary_switches','batch_involuntary_switches','system_boosts','system_memory_grants']


def summarize(rows):
    groups = {}
    for r in rows:
        groups.setdefault((r['scenario'],r['scheduler']),[]).append(r)
    results = []
    for (scenario,scheduler), data in sorted(groups.items()):
        item = dict(scenario=scenario,scheduler=scheduler,repetitions=len(data))
        for k in [*METRICS,*EXTRA]:
            v = [float(r[k]) for r in data if r.get(k) not in ('',None)]
            item[k] = mean(v) if v else None
            item[k+'_sd'] = stdev(v) if len(v)>1 else None
            item[k+'_n'] = len(v)
        results.append(item)
    return results


def write_csv(path, rows):
    with path.open('w',newline='') as f:
        w = csv.DictWriter(f,fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)


def compare(summary):
    out = []
    for phase in [r for r in summary if r['scheduler']=='scx_phase']:
        for base in [r for r in summary if r['scenario']==phase['scenario'] and r['scheduler']!='scx_phase']:
            for k in METRICS:
                x,y = phase[k],base[k]
                out.append(dict(scenario=phase['scenario'],baseline=base['scheduler'],metric=k,
                                phase_mean=x,baseline_mean=y,absolute_difference=x-y if x is not None and y is not None else None,
                                percent_change=100*(x-y)/y if x is not None and y not in (0,None) else None))
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('results',type=Path,nargs='?',default=Path('results/benchmark'))
    p.add_argument('--out',type=Path,default=Path('analysis/benchmark'))
    a = p.parse_args()
    path = a.results/'trials.csv' if a.results.is_dir() else a.results
    with path.open() as f:
        rows = list(csv.DictReader(f))
    if not rows: p.error('No completed trials')
    a.out.mkdir(parents=True,exist_ok=True)
    summary = summarize(rows)
    write_csv(a.out/'summary.csv',summary)
    comparisons = compare(summary)
    if comparisons: write_csv(a.out/'comparison.csv',comparisons)
    for scenario in sorted({r['scenario'] for r in summary}):
        data = {r['scheduler']:r for r in summary if r['scenario']==scenario}
        names = [s for s in ORDER if s in data]
        if len(names)!=3 or len({data[s]['repetitions'] for s in names})!=1:
            print(f'WARNING: incomplete/unbalanced results for {scenario}')
        dest = a.out/scenario; dest.mkdir(exist_ok=True)
        for key,label in METRICS.items():
            fig,ax = plt.subplots(figsize=(6,4))
            for i,s in enumerate(names):
                row = data[s]
                if row[key] is None:
                    ax.text(i,.02,'No samples',ha='center',transform=ax.get_xaxis_transform())
                    continue
                ax.bar(i,row[key],yerr=row[key+'_sd'],capsize=4, color=['#6b7280','#3973ac','#14866d'][ORDER.index(s)])
            ax.set_xticks(range(len(names)),names)
            ax.set_ylabel(label); ax.set_title(f'{scenario.capitalize()} contention')
            ax.set_ylim(bottom=0); ax.grid(axis='y',alpha=.25); ax.set_axisbelow(True)
            fig.tight_layout()
            for ext in ('png','pdf'): fig.savefig(dest/f'{key}.{ext}',dpi=300)
            plt.close(fig)
    print(f'Graphs and summary: {a.out}')


if __name__=='__main__':
    main()
