import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from run_experiments import DEFAULTS, parse_wrk, trials
from plot import summarize
import test_burst, test_confirm, test_faults, test_boost


class Tests(unittest.TestCase):
    def test_sweeps(self):
        for module, key in [(test_burst,'burst_us'),(test_confirm,'confirm'),
                            (test_faults,'faults'),(test_boost,'boost_us')]:
            plan=list(trials(key,module.VALUES,module.FIXED,module.SCENARIOS,DEFAULTS,3,42))
            self.assertEqual(len(plan),3*len(module.VALUES)*len(module.SCENARIOS))
            for row in plan:
                self.assertEqual(row['params'],{**DEFAULTS,**module.FIXED,key:row['value']})

    def test_wrk(self):
        text='''    Latency Distribution
     50%  700.0us
     99%  2.50ms
  1234 requests in 20.00s, 2.0MB read
  Socket errors: connect 0, read 1, write 2, timeout 3
  Non-2xx or 3xx responses: 4
Requests/sec: 61.70
'''
        m=parse_wrk(text)
        self.assertEqual(m['p99_ms'],2.5)
        self.assertEqual(m['requests_s'],61.7)
        self.assertEqual(m['socket_errors'],6)
        self.assertEqual(m['http_errors'],4)
        self.assertEqual(parse_wrk(text.replace('2.50ms','2500us'))['p99_ms'],2.5)
        with self.assertRaises(ValueError): parse_wrk('invalid')

    def test_plot(self):
        base=dict(scenario='test',value=1,p99_ms=2,requests_s=100,batch_mib_s=10,
                  socket_errors=0,http_errors=0,system_memory_grants=20,system_boosts=100,
                  elapsed_s=10,requests=1000,min_worker_jobs=5)
        r=summarize([base,dict(base,p99_ms=4)])[0]
        self.assertEqual(r['p99_ms'],3)
        self.assertEqual(r['system_memory_grants'],20)
        self.assertAlmostEqual(r['p99_ms_sd'],2**.5)
        with tempfile.TemporaryDirectory() as d:
            folder=Path(d)
            with (folder/'trials.csv').open('w',newline='') as f:
                writer=csv.DictWriter(f,fieldnames=base.keys()); writer.writeheader(); writer.writerows([base,dict(base,p99_ms=4)])
            for name in ('burst','confirm','faults','boost'):
                (folder/'manifest.json').write_text(json.dumps(dict(study=name,plan=[{},{}])))
                out=folder/name
                subprocess.run([sys.executable,str(Path(__file__).with_name(f'plot_{name}.py')),str(folder),'--out',str(out)],check=True)
                self.assertTrue((out/'p99_ms.png').is_file())
                self.assertTrue((out/'batch_mib_s.pdf').is_file())

if __name__=='__main__': unittest.main()
