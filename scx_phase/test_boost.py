#!/usr/bin/env python3
from run_experiments import main

# (scenario name, HTTP clients, compression workers, xz preset)
SCENARIOS = [('2_workers', 4, 2, 1), ('4_workers', 4, 4, 1)]
VALUES = [0, 250, 1000, 2000, 4000, 8000]
FIXED = {'memory': False}

if __name__ == '__main__':
    raise SystemExit(main('boost', 'boost_us', VALUES, FIXED, SCENARIOS))
