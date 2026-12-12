#!/usr/bin/env python3
"""One-factor performance sweeps using nginx, wrk and xz (not labelled bursts)."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import socket
import subprocess as sp
import tempfile
import time
from contextlib import ExitStack

DEFAULTS = dict(burst_us=3000, confirm=3, window_us=20000, faults=128,
                boost_us=500, memory=True)
BOUNDS = dict(burst_us=(1, 1000000), confirm=(1, 64), window_us=(1, 1000000),
              faults=(1, 1000000), boost_us=(0, 100000))
STATE = Path('/sys/kernel/sched_ext/state')
ENV = dict(os.environ, LC_ALL='C')


def validate(params):
    if set(params) != set(DEFAULTS) or type(params['memory']) is not bool:
        raise ValueError('Use the keys and types in params.example.json')
    for key, (lo, hi) in BOUNDS.items():
        if type(params[key]) is not int or not lo <= params[key] <= hi:
            raise ValueError(f'{key} must be an integer in {lo}..{hi}')


def trials(parameter, values, fixed, scenarios, base, repeats, seed):
    # Each candidate runs every scenario, in shuffled order per repetition.
    rng = random.Random(seed)
    for repeat in range(1, repeats + 1):
        block = [(value, scenario) for value in values for scenario in scenarios]
        rng.shuffle(block)
        for value, (name, clients, workers, preset) in block:
            params = {**base, **fixed, parameter: value}
            validate(params)
            yield dict(repeat=repeat, value=value, scenario=name, clients=clients,
                       workers=workers, preset=preset, params=params)


def parse_wrk(text):
    latency = re.search(r'^\s*99%\s+([\d.]+)(us|ms|s|m)\s*$', text, re.M)
    rate = re.search(r'Requests/sec:\s+([\d.]+)', text)
    count = re.search(r'(\d+) requests in ([\d.]+)(ms|s|m)', text)
    if not (latency and rate and count) or int(count[1]) == 0:
        raise ValueError('No valid wrk latency/throughput; inspect wrk.txt')
    errors = re.search(r'Socket errors: connect (\d+), read (\d+), write (\d+), timeout (\d+)', text)
    http_errors = re.search(r'Non-2xx or 3xx responses:\s*(\d+)', text)
    return dict(p99_ms=float(latency[1])*dict(us=.001, ms=1, s=1000, m=60000)[latency[2]],
                requests_s=float(rate[1]), requests=int(count[1]),
                wrk_seconds=float(count[2])*dict(ms=.001,s=1,m=60)[count[3]],
                socket_errors=sum(map(int, errors.groups())) if errors else 0,
                http_errors=int(http_errors[1]) if http_errors else 0)


def stop(p, sig=signal.SIGTERM):
    # Idempotent: never signal an already reaped process group.
    if p.poll() is not None:
        return
    # Kill only our own process group, including an unfinished xz child.
    for s, timeout in [(sig, 5), (signal.SIGKILL, 3)]:
        try:
            os.killpg(p.pid, s)
        except ProcessLookupError:
            pass
        try:
            p.wait(timeout=timeout)
            return
        except sp.TimeoutExpired:
            pass
    raise RuntimeError(f'Could not stop PID {p.pid}')


def start(stack, cmd, log, sig=signal.SIGTERM):
    out = stack.enter_context(log.open('wb'))
    p = sp.Popen(cmd, stdout=out, stderr=sp.STDOUT, start_new_session=True, env=ENV)
    stack.callback(stop, p, sig)
    return p


def wait_for(p, predicate, name, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if p.poll() is not None:
            raise RuntimeError(f'{name} exited with {p.returncode}; inspect log')
        if predicate():
            return
        time.sleep(.05)
    raise RuntimeError(f'{name} was not ready')


def pin(cpu, *cmd):
    return ['taskset', '-c', str(cpu), *map(str, cmd)]


def port_available():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def listening(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.2):
            return True
    except OSError:
        return False


def run_trial(args, row, folder):
    folder.mkdir()
    params = row['params']
    (folder/'trial.json').write_text(json.dumps(row, indent=2))
    if STATE.read_text().strip() != 'disabled':
        raise RuntimeError('Stop the already active sched_ext scheduler first')
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='phase-http-')))
        (tmp/'html').mkdir()
        shutil.copyfile(args.http_file, tmp/'html/page')
        port = port_available()
        # Private, loopback-only server; never modify the system nginx configuration.
        conf = tmp/'nginx.conf'
        conf.write_text(f'''daemon off;
master_process off;
worker_processes 1;
pid {tmp}/nginx.pid;
error_log stderr warn;
events {{ worker_connections 1024; }}
http {{ access_log off; client_body_temp_path {tmp}/body;
proxy_temp_path {tmp}/proxy; fastcgi_temp_path {tmp}/fastcgi;
uwsgi_temp_path {tmp}/uwsgi; scgi_temp_path {tmp}/scgi;
server {{ listen 127.0.0.1:{port}; root {tmp}/html;
location = /page {{ }} location / {{ return 404; }} }} }}
''')
        cmd = [str(args.scheduler)]
        for key in ('burst_us','confirm','window_us','faults','boost_us'):
            cmd += ['--'+key.replace('_','-'), str(params[key])]
        if not params['memory']:
            cmd += ['--no-memory']
        ready, status = folder/'ready', folder/'scheduler_status.json'
        cmd += ['--ready-file', str(ready), '--status', str(status)]
        scheduler = start(stack, cmd, folder/'scheduler.log', signal.SIGINT)
        wait_for(scheduler, lambda: ready.exists() and STATE.read_text().strip() == 'enabled', 'scheduler')
        nginx = start(stack, pin(args.cpu, 'nginx','-p',str(tmp)+'/', '-c',conf), folder/'nginx.log')
        wait_for(nginx, lambda: listening(port), 'nginx')
        url = f'http://127.0.0.1:{port}/page'
        # Prime the file cache and make sure HTTP returns the intended file.
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/page")
            response = conn.getresponse()
            if response.status != 200 or response.read() != (tmp/'html/page').read_bytes():
                raise RuntimeError('Unexpected HTTP response')
        finally:
            conn.close()
        wrk = pin(args.client_cpu, 'wrk','-t1','-c',row['clients'], '-d',f'{args.seconds}s', '--latency', url)
        # Real compression jobs, not CPU-time-controlled loops. One line per completed job.
        worker_cmd = pin(args.cpu, 'bash','-c',
                         'while xz -T1 -"$1" -c -- "$2" >/dev/null; do echo done; done; exit 1',
                         'worker', row['preset'], args.corpus)
        workers = []
        started = time.monotonic()
        for i in range(row['workers']):
            workers.append(start(stack, worker_cmd, folder/f'worker{i}.log'))
        benchmark = start(stack, wrk, folder/'wrk.txt')
        try:
            code = benchmark.wait(timeout=args.seconds+30)
        finally:
            elapsed = time.monotonic() - started
        if code or any(p.poll() is not None for p in [scheduler, nginx, *workers]):
            raise RuntimeError('A workload or scheduler exited early; inspect logs')
        for p in workers:
            stop(p)
        stop(nginx)
        stop(scheduler, signal.SIGINT)
        if scheduler.returncode != 0:
            raise RuntimeError('Scheduler reported an error; inspect scheduler.log')
        stats = json.loads(status.read_text())
        if not stats['ok'] or stats['config'] != params or stats['missing_state'] or stats['dropped']:
            raise RuntimeError('Scheduler status/configuration mismatch')
        counts = [(folder/f'worker{i}.log').read_text().splitlines().count('done')
                  for i in range(row['workers'])]
        metrics = parse_wrk((folder/'wrk.txt').read_text())
        # This is completed input MiB per measured wall second, not compressed output size.
        metrics.update(batch_mib_s=sum(counts)*args.corpus.stat().st_size/2**20/elapsed,
                       min_worker_jobs=min(counts), batch_jobs=sum(counts), elapsed_s=elapsed,
                       system_memory_grants=stats['memory_slice_grants'],
                       system_boosts=stats['boosts'])
        return {**{k:v for k,v in row.items() if k != 'params'}, **params, **metrics}


def main(study, parameter, values, fixed, scenarios):
    parser = argparse.ArgumentParser(description=f'Independent {study} sweep')
    parser.add_argument('--scheduler', type=Path)
    parser.add_argument('--params', type=Path, default=Path('params.example.json'))
    parser.add_argument('--corpus', type=Path, help='Actual file to repeatedly compress')
    parser.add_argument('--http-file', type=Path, help='Small real HTML/text/image file to serve')
    parser.add_argument('--cpu', type=int)
    parser.add_argument('--client-cpu', type=int)
    parser.add_argument('--seconds', type=int, default=20)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--values', nargs='+', type=int, default=values)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--out', type=Path, default=Path('results')/study)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    base = json.loads(args.params.read_text())
    validate(base)
    if args.repeats < 1 or args.seconds < 1 or len(set(args.values)) != len(args.values):
        parser.error('Positive repeats/seconds and distinct candidates required')
    plan = list(trials(parameter, args.values, fixed, scenarios, base, args.repeats, args.seed))
    if study in ('burst','confirm') and base['boost_us'] == 0:
        parser.error('A nonzero provisional boost is necessary for burst/confirmation performance tuning')
    if args.dry_run:
        print(json.dumps(plan, indent=2)); return 0
    if os.geteuid() != 0 or not STATE.exists():
        parser.error('Run as root on a sched_ext-enabled Linux kernel')
    for name in ('scheduler','corpus','http_file'):
        path = getattr(args, name)
        if not path or not path.is_file() or path.stat().st_size == 0:
            parser.error(f'Provide a nonempty --{name.replace("_","-")} file')
        setattr(args, name, path.resolve())
    for tool in ('nginx','wrk','xz','taskset','bash'):
        if not shutil.which(tool):
            parser.error(f'Missing executable: {tool}')
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 2:
        parser.error('At least two allowed logical CPUs are required')
    args.cpu = cpus[-1] if args.cpu is None else args.cpu
    args.client_cpu = cpus[0] if args.client_cpu is None else args.client_cpu
    if args.cpu == args.client_cpu or not {args.cpu,args.client_cpu} <= set(cpus):
        parser.error('Choose two different allowed logical CPUs')
    os.sched_setaffinity(0, {args.client_cpu})
    # Treat a termination request like Ctrl-C so ExitStack still cleans up.
    def interrupted(sig, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    args.out = args.out.resolve(); args.out.mkdir(parents=True, exist_ok=False)
    def fingerprint(path):
        h = hashlib.sha256()
        with path.open('rb') as f:
            for block in iter(lambda: f.read(1024*1024), b''): h.update(block)
        return dict(path=str(path), sha256=h.hexdigest(), bytes=path.stat().st_size)
    manifest = dict(study=study, parameter=parameter, seconds=args.seconds, seed=args.seed,
                    cpu=args.cpu, client_cpu=args.client_cpu, kernel=os.uname().release,
                    scheduler=fingerprint(args.scheduler), corpus=fingerprint(args.corpus),
                    http_file=fingerprint(args.http_file), plan=plan)
    (args.out/'manifest.json').write_text(json.dumps(manifest, indent=2))
    with (args.out/'trials.csv').open('w', newline='') as f:
        writer = None
        for i, row in enumerate(plan, 1):
            print(f'{i}/{len(plan)}: {parameter}={row["value"]}, {row["scenario"]}', flush=True)
            result = run_trial(args, row, args.out/f'trial_{i:03d}')
            if writer is None:
                writer = csv.DictWriter(f, fieldnames=result.keys()); writer.writeheader()
            writer.writerow(result); f.flush()
            if result['min_worker_jobs'] < 3 or result['requests'] < 100:
                print('WARNING: small sample; consider longer trials or a smaller corpus before tuning.')
    return 0
