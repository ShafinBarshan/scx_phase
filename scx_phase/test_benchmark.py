#!/usr/bin/env python3
"""Local tests; do not attach BPF or require root."""
import argparse
import csv
import json
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import benchmark as b
from benchmark_worker import prepare_db
from plot_benchmark import compare, summarize


class BenchmarkTests(unittest.TestCase):
    def test_plan(self):
        rows = list(b.plan(3,42))
        self.assertEqual(len(rows),18)
        for rep in range(1,4):
            block = [r for r in rows if r['repeat']==rep]
            self.assertEqual(len({(r['scheduler'],r['scenario']) for r in block}),6)
            self.assertEqual(len({r['seed'] for r in block}),1)

    def test_workers_and_runner(self):
        # Fake the SCX sysfs state, but actually execute SQLite, GCC and process cleanup.
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            scx = d/'scx'; (scx/'root').mkdir(parents=True)
            (scx/'state').write_text('disabled'); (scx/'enable_seq').write_text('0')
            (scx/'root/ops').write_text('')
            db = d/'data.sqlite'; prepare_db(db)
            params = dict(burst_us=4000,confirm=3,window_us=20000,faults=128,boost_us=500,memory=True)
            fake = '''#!/usr/bin/env python3
import json,signal,sys,time
from pathlib import Path
scx=Path(SCX_PATH)
args=sys.argv[1:]
name='scx_phase' if args else 'simple'
def stop(*_):
    (scx/'state').write_text('disabled')
    if args:
        Path(args[args.index('--status')+1]).write_text(json.dumps({'ok':True,'config':PARAMS,'missing_state':0,'dropped':0,'boosts':1,'memory_slice_grants':2}))
    sys.exit(0)
signal.signal(signal.SIGINT,stop)
(scx/'enable_seq').write_text(str(int((scx/'enable_seq').read_text())+1))
(scx/'root/ops').write_text(name)
(scx/'state').write_text('enabled')
if args: Path(args[args.index('--ready-file')+1]).touch()
while True: time.sleep(.1)
'''.replace('SCX_PATH',repr(str(scx))).replace('PARAMS',repr(params))
            binary=d/'fake_sched'; binary.write_text(fake); binary.chmod(0o755)
            source=Path(__file__).with_name('workload.c')
            if not source.exists():
                source=d/'tiny.c'; source.write_text('int sum(int a,int b){return a+b;}')
            a=argparse.Namespace(simple=binary,phase=binary,simple_ops='simple',cpu=min(os.sched_getaffinity(0)),
                                 workers=2,source=source.resolve(),rate=50,warmup=0,seconds=2)
            rows=[]
            with patch.object(b,'SCX',scx):
                for i,(scheduler,scenario) in enumerate([('eevdf','compile'),('scx_simple','analytics'),('scx_phase','compile')]):
                    row=dict(scheduler=scheduler,scenario=scenario,repeat=1,seed=43)
                    result=b.run_trial(a,row,d/f'trial_{i}',params,db)
                    self.assertEqual(result['offered'],100)
                    self.assertGreater(result['completed'],0)
                    self.assertGreater(result['batch_jobs'],0)
                    self.assertEqual(b.state(),'disabled')
                    rows.append(result)
            self.assertEqual(len(summarize(rows)),3)
            self.assertEqual(len(compare(summarize(rows))),4)

if __name__=='__main__': unittest.main()
