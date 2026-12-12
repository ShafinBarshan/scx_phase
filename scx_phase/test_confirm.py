#!/usr/bin/env python3
from run_experiments import main

# (scenario name, HTTP clients, compression workers, xz preset)
SCENARIOS = [('1_client', 1, 2, 1), ('16_clients', 16, 2, 1)]
VALUES = [1, 2, 3, 4, 6, 8]
FIXED = {'memory': False}

if __name__ == '__main__':
    raise SystemExit(main('confirm', 'confirm', VALUES, FIXED, SCENARIOS))
