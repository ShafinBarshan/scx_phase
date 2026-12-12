#!/usr/bin/env python3
"""Independent SQLite request and batch workers; no scheduler-specific logic."""
import argparse
import csv
import json
from pathlib import Path
import random
import resource
import sqlite3
import subprocess
import time

NS = 1_000_000_000
ROWS = 120_000


def prepare_db(path, seed=42, rows=ROWS):
    rng = random.Random(seed)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE records (id INTEGER PRIMARY KEY, category INTEGER, value INTEGER, payload TEXT)')
        db.executemany('INSERT INTO records VALUES (?,?,?,?)',
                       ((i, rng.randrange(128), rng.randrange(100000), rng.randbytes(48).hex())
                        for i in range(1, rows+1)))
    return rows


def open_db(path):
    db = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
    db.execute('PRAGMA temp_store=MEMORY')
    return db


def wait_until(ns):
    while (left := ns - time.monotonic_ns()) > 0:
        time.sleep(left / NS)


def schedule(folder, output):
    output.with_suffix('.ready').touch()
    plan = folder/'schedule.json'
    while not plan.exists():
        time.sleep(.02)
    return json.loads(plan.read_text())


def requests(db, start, end, rate, seed, rows, out):
    # Open-loop intended arrival times; no catch-up burst after an expired release.
    period = NS // rate
    rng = random.Random(seed)
    data = []
    release = start
    while release < end:
        wait_until(release)
        now = time.monotonic_ns()
        key = rng.randrange(1, rows-16)  # Same key sequence even when a release is skipped.
        if now >= release + period:
            data.append((release, '', '', 1, 1))
        else:
            result = db.execute('SELECT value,payload FROM records WHERE id BETWEEN ? AND ?', (key,key+15)).fetchall()
            if len(result) != 16:
                raise RuntimeError('Unexpected indexed query result')
            done = time.monotonic_ns()
            data.append((release, now, done, 0, int(done > release+period)))
        release += period
    if out is not None:
        with out.with_suffix('.csv').open('w', newline='') as f:
            w = csv.writer(f)
            w.writerow(['release_ns','start_ns','end_ns','skipped','deadline_miss'])
            w.writerows(data)
    return dict(offered=len(data), completed=sum(not r[3] for r in data),
                skipped=sum(r[3] for r in data), deadline_misses=sum(r[4] and not r[3] for r in data))


def usage():
    a = resource.getrusage(resource.RUSAGE_SELF)
    b = resource.getrusage(resource.RUSAGE_CHILDREN)
    return [a.ru_minflt+b.ru_minflt, a.ru_majflt+b.ru_majflt,
            a.ru_nvcsw+b.ru_nvcsw, a.ru_nivcsw+b.ru_nivcsw]


def batch_job(kind, db_path, source, rows, job):
    if kind == 'compile':
        subprocess.run(['gcc','-O2','-c',str(source),'-o','/dev/null'], check=True)
    else:
        # Fresh read-only analytical query on identical data every job.
        lo = 1
        with open_db(db_path) as db:
            result = db.execute('SELECT category,count(*),sum(value),sum(length(payload)) '
                                'FROM records WHERE id BETWEEN ? AND ? GROUP BY category '
                                'ORDER BY sum(value) DESC', (lo,rows)).fetchall()
        db.close()
        if not result:
            raise RuntimeError('Empty analytical query')


def batch(args, plan):
    wait_until(plan['warm_start'])
    jobs = 0
    measured = 0
    totals = [0]*4
    while time.monotonic_ns() < plan['end']:
        start = time.monotonic_ns()
        before = usage()
        batch_job(args.kind,args.db,args.source,args.rows,jobs)
        after = usage()
        end = time.monotonic_ns()
        jobs += 1
        # Count only complete jobs inside the shared measurement interval.
        if start >= plan['start'] and end <= plan['end']:
            measured += 1
            totals = [x+y-z for x,y,z in zip(totals,after,before)]
    return dict(jobs=measured, minor_faults=totals[0],major_faults=totals[1],
                voluntary_switches=totals[2],involuntary_switches=totals[3])


def main():
    p = argparse.ArgumentParser()
    p.add_argument('kind', choices=['requests','compile','analytics'])
    p.add_argument('--db',type=Path,required=True)
    p.add_argument('--source',type=Path,required=True)
    p.add_argument('--folder',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--rate',type=int,required=True)
    p.add_argument('--rows',type=int,required=True)
    p.add_argument('--seed',type=int,required=True)
    a = p.parse_args()
    if a.kind == 'requests':
        with open_db(a.db) as db:
            db.execute('SELECT count(*) FROM records').fetchone()
            plan = schedule(a.folder,a.output)
            requests(db,plan['warm_start'],plan['start'],a.rate,a.seed+1,a.rows,None)
            result = requests(db,plan['start'],plan['end'],a.rate,a.seed,a.rows,a.output)
        db.close()
    else:
        plan = schedule(a.folder,a.output)
        result = batch(a,plan)
    a.output.write_text(json.dumps(result,indent=2))


if __name__ == '__main__':
    main()
