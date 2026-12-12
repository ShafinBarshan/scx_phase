#!/usr/bin/env python3
from run_experiments import main

# (scenario name, HTTP clients, compression workers, xz preset)
SCENARIOS = [('2_clients', 2, 2, 1), ('8_clients', 8, 2, 1)]
VALUES = [500, 1000, 2000, 3000, 4000, 6000, 10000]
FIXED = {'confirm': 1, 'memory': False}

if __name__ == '__main__':
    raise SystemExit(main('burst', 'burst_us', VALUES, FIXED, SCENARIOS))
