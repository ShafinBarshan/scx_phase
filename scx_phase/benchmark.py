#!/usr/bin/env python3
"""Compare stock EEVDF, scx_simple and calibrated scx_phase."""
import argparse
import csv
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import statistics
import subprocess as sp
import sys
import time

from benchmark_worker import NS, prepare_db, ROWS
from run_experiments import validate, start, stop, wait_for, pin

SCX = Path('/sys/kernel/sched_ext')
SCHEDULERS = ('eevdf','scx_simple','scx_phase')
SCENARIOS = ('compile','analytics')


def state():
    return (SCX/'state').read_text().strip()


def ops():
    return (SCX/'root/ops').read_text().strip()


def seq():
    return int((SCX/'enable_seq').read_text())


def plan(repeats, seed, schedulers=SCHEDULERS, scenarios=SCENARIOS):
    rng = random.Random(seed)
    for rep in range(1,repeats+1):
        block = [(s,w) for s in schedulers for w in scenarios]
        rng.shuffle(block)
        for scheduler,scenario in block:
            yield dict(repeat=rep,scheduler=scheduler,scenario=scenario,seed=seed+rep)


def percentile(values,q):
    if not values:
        return None
    a = sorted(values)
    i = (len(a)-1)*q
    lo = int(i)
    return a[lo]+(a[min(lo+1,len(a)-1)]-a[lo])*(i-lo)


def metrics(folder, seconds):
    request = json.loads((folder/'requests.json').read_text())
    with (folder/'requests.csv').open() as f:
        records = list(csv.DictReader(f))
    latency = [(int(r['end_ns'])-int(r['release_ns']))/1e6 for r in records if r['end_ns']]
    if len(records) != request['offered'] or len(latency) != request['completed'] or not request['offered']:
        raise RuntimeError('Invalid request counts')
    workers = [json.loads(p.read_text()) for p in sorted(folder.glob('batch_*.json'))]
    jobs = sum(w['jobs'] for w in workers)
    return dict(p50_ms=percentile(latency,.5),p99_ms=percentile(latency,.99),
                completed_requests_s=request['completed']/seconds,
                missed_pct=100*(request['skipped']+request['deadline_misses'])/request['offered'],
                offered=request['offered'],completed=request['completed'],skipped=request['skipped'],
                deadline_misses=request['deadline_misses'],batch_jobs_s=jobs/seconds,batch_jobs=jobs,
                min_worker_jobs=min(w['jobs'] for w in workers),
                batch_minor_faults=sum(w['minor_faults'] for w in workers),
                batch_major_faults=sum(w['major_faults'] for w in workers),
                batch_voluntary_switches=sum(w['voluntary_switches'] for w in workers),
                batch_involuntary_switches=sum(w['involuntary_switches'] for w in workers))


def require_scheduler(name, expected_seq, scheduler=None):
    if scheduler is not None and scheduler.poll() is not None:
        raise RuntimeError('Scheduler exited during benchmark')
    if seq()!=expected_seq:
        raise RuntimeError('Unexpected sched_ext attachment/restart')
    if name == 'eevdf':
        if state() != 'disabled':
            raise RuntimeError('EEVDF trial interrupted by sched_ext attachment')
    elif state() != 'enabled' or ops() != name:
        raise RuntimeError('Wrong active sched_ext scheduler')


def run_trial(a, row, folder, params, db):
    folder.mkdir()
    (folder/'trial.json').write_text(json.dumps(row,indent=2))
    if state() != 'disabled':
        raise RuntimeError('Stop other sched_ext schedulers first')
    expected_seq = seq()
    scheduler = None
    name = {'eevdf':'eevdf','scx_simple':a.simple_ops,'scx_phase':'scx_phase'}[row['scheduler']]
    with ExitStack() as stack:
        if row['scheduler'] != 'eevdf':
            if row['scheduler'] == 'scx_simple':
                cmd = [str(a.simple)]  # Stock weighted vtime, not -f.
            else:
                cmd = [str(a.phase)]
                for key in ('burst_us','confirm','window_us','faults','boost_us'):
                    cmd += ['--'+key.replace('_','-'),str(params[key])]
                if not params['memory']:
                    cmd += ['--no-memory']
                cmd += ['--ready-file',str(folder/'scheduler.ready'),'--status',str(folder/'scheduler_status.json')]
            (folder/'scheduler_command.json').write_text(json.dumps(cmd))
            scheduler = start(stack,cmd,folder/'scheduler.log',signal.SIGINT)
            wait_for(scheduler,lambda: state()=='enabled' and ops()==name and
                     (row['scheduler']!='scx_phase' or (folder/'scheduler.ready').exists()),'scheduler')
            expected_seq += 1
        require_scheduler(name,expected_seq,scheduler)
        worker = Path(__file__).with_name('benchmark_worker.py').resolve()
        processes = []
        outputs = []
        for kind, label in [('requests','requests')]+[(row['scenario'],f'batch_{i}') for i in range(a.workers)]:
            output = folder/f'{label}.json'
            cmd = pin(a.cpu,sys.executable,worker,kind,'--db',db,'--source',a.source,
                      '--folder',folder,'--output',output,'--rate',a.rate,'--rows',ROWS,'--seed',row['seed'])
            processes.append(start(stack,cmd,folder/f'{label}.log'))
            outputs.append(output)
        for proc,output in zip(processes,outputs):
            wait_for(proc,output.with_suffix('.ready').exists,'worker')
        warm_start = time.monotonic_ns()+NS
        timing = dict(warm_start=warm_start,start=warm_start+a.warmup*NS,
                      end=warm_start+(a.warmup+a.seconds)*NS)
        tmp = folder/'schedule.tmp'
        tmp.write_text(json.dumps(timing))
        tmp.rename(folder/'schedule.json')
        while any(p.poll() is None for p in processes):
            require_scheduler(name,expected_seq,scheduler)
            if any(p.poll() not in (None,0) for p in processes):
                raise RuntimeError('Workload failed; inspect worker logs')
            if time.monotonic_ns()>timing['end']+30*NS:
                raise RuntimeError('Workload did not finish in time')
            time.sleep(.1)
        if any(p.returncode for p in processes):
            raise RuntimeError('Workload failed; inspect worker logs')
        require_scheduler(name,expected_seq,scheduler)
        result = metrics(folder,a.seconds)
        if scheduler is not None:
            stop(scheduler,signal.SIGINT)
            if scheduler.returncode != 0:
                raise RuntimeError('Scheduler failed at shutdown')
            if row['scheduler']=='scx_phase':
                stats = json.loads((folder/'scheduler_status.json').read_text())
                if not stats['ok'] or stats['config']!=params or stats['missing_state'] or stats['dropped']:
                    raise RuntimeError('scx_phase status/configuration mismatch')
                result.update(system_boosts=stats['boosts'],system_memory_grants=stats['memory_slice_grants'])
        if state() != 'disabled' or seq()!=expected_seq:
            raise RuntimeError('Unexpected scheduler state at end of trial')
        result.setdefault('system_boosts',None)
        result.setdefault('system_memory_grants',None)
        return {**row,**result}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--phase',type=Path)
    p.add_argument('--simple',type=Path)
    p.add_argument('--params',type=Path,default=Path('parameters.json'))
    p.add_argument('--source',type=Path,default=Path('workload.c'),help='Standalone real C source for GCC; compiled, never executed')
    p.add_argument('--out',type=Path,default=Path('results/benchmark'))
    p.add_argument('--cpu',type=int)
    p.add_argument('--control-cpu',type=int)
    p.add_argument('--seconds',type=int,default=20)
    p.add_argument('--warmup',type=int,default=3)
    p.add_argument('--repeats',type=int,default=3)
    p.add_argument('--rate',type=int,default=50,help='Offered SQLite requests per second')
    p.add_argument('--workers',type=int,default=2)
    p.add_argument('--seed',type=int,default=42)
    p.add_argument('--simple-ops',default='simple',help='Stock kernel v7.0 reports simple')
    p.add_argument('--scenario',choices=SCENARIOS,nargs='+',default=list(SCENARIOS))
    p.add_argument('--dry-run',action='store_true')
    a = p.parse_args()
    params = json.loads(a.params.read_text()); validate(params)
    if min(a.seconds,a.repeats,a.rate,a.workers)<1 or a.warmup<0 or a.rate>10000 or len(set(a.scenario))!=len(a.scenario):
        p.error('Positive duration, repetitions, rate (<=10000), workers; nonnegative warmup; distinct scenarios')
    rows = list(plan(a.repeats,a.seed,scenarios=a.scenario))
    if a.dry_run:
        print(json.dumps({'params':params,'trials':rows},indent=2)); return
    if os.geteuid()!=0 or not (SCX/'enable_seq').exists() or not (SCX/'state').exists():
        p.error('Run as root on the sched_ext-enabled kernel (state and enable_seq required)')
    if state()!='disabled':
        p.error('Stop any active sched_ext scheduler first')
    for key in ('phase','simple','source'):
        path = getattr(a,key)
        if not path or not path.is_file() or (key!='source' and not os.access(path,os.X_OK)):
            p.error(f'Provide valid --{key}')
        setattr(a,key,path.resolve())
    for tool in ('gcc','taskset','lscpu'):
        if not shutil.which(tool): p.error(f'Missing {tool}')
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus)<2: p.error('Two allowed logical CPUs required')
    a.cpu = cpus[-1] if a.cpu is None else a.cpu
    a.control_cpu = cpus[0] if a.control_cpu is None else a.control_cpu
    if a.cpu==a.control_cpu or not {a.cpu,a.control_cpu}<=set(cpus): p.error('Select two distinct allowed CPUs')
    # The controller and scheduler loaders inherit this affinity; workers explicitly
    # widen theirs to the chosen workload CPU within the same cpuset.
    os.sched_setaffinity(0,{a.control_cpu})
    a.out = a.out.resolve(); a.out.mkdir(parents=True,exist_ok=False)
    db = a.out/'corpus.sqlite'
    prepare_db(db,a.seed)
    if 'compile' in a.scenario:
        sp.run(['gcc','-O2','-c',str(a.source),'-o','/dev/null'],check=True)
    meta = {'kernel':os.uname().release,'params':params,'settings':vars(a),'trials':rows,
            'source_sha256':hashlib.sha256(a.source.read_bytes()).hexdigest(),
            'db_sha256':hashlib.sha256(db.read_bytes()).hexdigest(),
            'gcc':sp.check_output(['gcc','--version'],text=True).splitlines()[0]}
    (a.out/'manifest.json').write_text(json.dumps(meta,indent=2,default=str))
    (a.out/'lscpu.txt').write_text(sp.check_output(['lscpu'],text=True))
    # SIGTERM should also unwind context managers rather than orphan workers.
    signal.signal(signal.SIGTERM,lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    with (a.out/'trials.csv').open('w',newline='') as f:
        writer = None
        for i,row in enumerate(rows,1):
            print(f'[{i}/{len(rows)}] {row["scheduler"]} / {row["scenario"]} / rep {row["repeat"]}',flush=True)
            result = run_trial(a,row,a.out/f'trial_{i:03d}',params,db)
            if writer is None:
                writer = csv.DictWriter(f,fieldnames=list(result)); writer.writeheader()
            writer.writerow(result); f.flush()
            if result['min_worker_jobs']<3 or result['completed']<100:
                print('WARNING: small sample; interpret latency/throughput cautiously',file=sys.stderr)
    print(f'Completed: {a.out / "trials.csv"}')


if __name__=='__main__':
    main()
