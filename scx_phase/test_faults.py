#!/usr/bin/env python3
from run_experiments import main

# (scenario name, HTTP clients, compression workers, xz preset)
SCENARIOS = [('xz_fast', 4, 1, 1), ('xz_standard', 4, 1, 6)]
VALUES = [1, 16, 128, 1024, 8192, 32768, 1000000]
FIXED = {'memory': True, 'window_us': 20000, 'boost_us': 0}

if __name__ == '__main__':
    raise SystemExit(main('faults', 'faults', VALUES, FIXED, SCENARIOS))
