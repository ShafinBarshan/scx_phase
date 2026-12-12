# scx_phase — Build and Run Instructions

`scx_phase` is a phase-aware Linux scheduler implemented using `sched_ext` and based on `scx_simple`. It classifies tasks using CPU bursts and page-fault rates, applies a virtual-time boost to interactive tasks, and grants fault-heavy tasks a 40 ms time slice (20 ms for other tasks).

## 1. Requirements

- Linux with `sched_ext` enabled (`CONFIG_SCHED_CLASS_EXT=y`) and BPF/BTF support.
- A compatible Linux source tree containing `tools/sched_ext/`. The project targets the Linux 7.0 interface.
- GCC, Clang/LLVM with BPF support, Make, Python 3.9 or later, and the kernel tools' build dependencies.
- At least two available logical CPUs for the performance experiments.

The reported experiments were run on Ubuntu 26.04.1 LTS, kernel `7.0.0-43-generic`, in a VM with four logical CPUs and approximately 7.3 GiB of RAM. See `environment.txt` for the full recorded environment. Use a Linux VM on VirtualBox.

On Ubuntu/Debian, install the required tools:

```bash
sudo apt update
sudo apt install build-essential clang llvm pkg-config libelf-dev zlib1g-dev \
    libzstd-dev git python3 python3-matplotlib util-linux nginx wrk xz-utils
```

Check the running kernel and CPU availability:

```bash
uname -r
ls /sys/kernel/sched_ext/
cat /sys/kernel/sched_ext/state
ls -l /sys/kernel/btf/vmlinux
lscpu -e=CPU,CORE,SOCKET,ONLINE
```

## 2. Build the scheduler

Download or clone this repository into a directory outside the Linux source tree. Run the following commands from the repository root.

Use your existing compatible source tree. If you need the upstream Linux 7.0 sources, they are available from [Linux v7.0 Git tag](https://github.com/torvalds/linux/tree/v7.0).

```bash
export LINUX_TREE="$HOME/linux_7.0"  # Change to your actual source path
ls "$LINUX_TREE/tools/sched_ext/Makefile"

make test
make install-scheduler LINUX_TREE="$LINUX_TREE"
make -C "$LINUX_TREE/tools/sched_ext" -j"$(nproc)" scx_phase scx_simple
```

`make test` builds the standalone C classifier tests and the functional workload, and runs the Python tests. The installer copies `scx_phase.c`, `scx_phase.bpf.c`, and `scx_phase.h` into the kernel tools directory, backs up existing files, and adds the necessary Makefile entries. It supports both an unmodified tree and a tree with an earlier `scx_phase` installation, provided the Makefile has the expected target structure.

Set the executable paths:

```bash
export SCX_BIN="$LINUX_TREE/tools/sched_ext/build/bin/scx_phase"
export SIMPLE_BIN="$LINUX_TREE/tools/sched_ext/build/bin/scx_simple"
ls -l "$SCX_BIN" "$SIMPLE_BIN"
"$SCX_BIN" --help
```

If the binaries are built elsewhere, locate them and adjust the variables:

```bash
find "$LINUX_TREE/tools/sched_ext" -type f -executable \
    \( -name scx_phase -o -name scx_simple \)
```

Recompiling the entire kernel is not necessary if the running kernel is already compatible. Rebuild the scheduler after changing its C/header sources, but not after changing command-line parameters or restarting a persistent VM. Restore the exported variables in new terminals.

## 3. Run the final scheduler

The final configuration used in the report (`parameters.json`) is:

| Parameter | Value |
|---|---:|
| Burst threshold | 4,000 µs |
| Confirmation count | 3 |
| Fault observation window | 20,000 µs of CPU time |
| Fault threshold | 1,024 faults per nominal window |
| Virtual-time boost | 4,000 µs |
| Memory classification | Enabled |
| Normal / memory slice | 20 / 40 ms |

The standalone executable uses its built-in defaults unless arguments are supplied. To run with the final configuration:

```bash
sudo "$SCX_BIN" --burst-us 4000 --confirm 3 --window-us 20000 \
    --faults 1024 --boost-us 4000
```

In a second terminal, check:

```bash
cat /sys/kernel/sched_ext/state
cat /sys/kernel/sched_ext/root/ops
```

The expected output is `enabled` and `scx_phase`. Press Ctrl+C in the scheduler terminal to detach it. The state should return to `disabled`.

## 4. Live functional test

This uses the original controlled-test configuration (different from the final calibrated configuration) to verify classification and scheduling actions. Build the workload using `make` if not already built.

Create a new output directory; do not overwrite the supplied `functional_test/` data.

```bash
mkdir functional_reproduction
cat > functional_reproduction/plan.csv <<'PLAN'
kind,duration_ms,burst_us,period_us,jitter_pct,expected
periodic,2000,500,60000,0,1
compute,2000,0,0,0,2
fault_churn,3000,0,0,0,3
compute,2000,0,0,0,2
periodic,2000,500,60000,0,1
PLAN
```

In terminal 1, launch a competing task and the demonstration workload (adjust CPU 1 if necessary):

```bash
taskset -c 1 yes > /dev/null &
BG=$!
taskset -c 1 ./build/workload --plan functional_reproduction/plan.csv \
    --out functional_reproduction --wait
```

The workload prints `READY` followed by its thread ID and waits for Enter. In terminal 2, from the same repository root, set `SCX_BIN` as in Section 2 and start tracing that thread:

```bash
read -rp 'Workload TID: ' TID
sudo "$SCX_BIN" --burst-us 3000 --confirm 3 --window-us 20000 \
    --faults 128 --boost-us 500 --trace-tid "$TID" \
    --events functional_reproduction/events.csv \
    --status functional_reproduction/status.json
```

After the scheduler prints `READY`, press Enter in terminal 1. When the workload completes, run `kill "$BG"` in terminal 1 and press Ctrl+C in terminal 2 to flush the trace. Then inspect:

```bash
python3 -m json.tool functional_reproduction/status.json
```

Expected classification sequence after detection delays: interactive, compute, memory, compute, interactive. Check that status reports success, no missing task state and no dropped events. The trace's `phase`, `granted_slice_ns`, and `boosted` columns record classifications and scheduling decisions. The following command summarizes the dominant event classification and actual recorded slice/boost counts, rejecting incomplete CSV rows:

```bash
python3 - <<'PY'
import csv
from collections import Counter
from pathlib import Path
p = Path('functional_reproduction')
with (p / 'events.csv').open() as f:
    events = list(csv.DictReader(f))
with (p / 'phases.csv').open() as f:
    phases = list(csv.DictReader(f))
assert events and all(None not in e and None not in e.values() for e in events), 'Incomplete trace'
names = ['UNKNOWN', 'INTERACTIVE', 'COMPUTE', 'MEMORY']
for phase in phases:
    counts = Counter(int(e['phase']) for e in events
                     if int(phase['start_ns']) <= int(e['time_ns']) < int(phase['end_ns']))
    dominant = names[counts.most_common(1)[0][0]] if counts else 'NO DATA'
    print(phase['kind'], 'expected:', names[int(phase['expected'])], 'dominant:', dominant)
grants = Counter((names[int(e['phase'])], int(e['granted_slice_ns']) // 1000000)
                 for e in events if int(e['granted_slice_ns']) > 0)
print('Slice grants (phase, ms):', dict(grants))
print('Boosts:', dict(Counter(names[int(e['phase'])] for e in events if int(e['boosted']))))
PY
```

Memory-classified tasks should receive 40 ms grants and other tasks 20 ms; nonzero boosts should occur only for interactive shared-queue enqueues. A grant is not a guarantee of uninterrupted execution. Use a fresh output directory for another run.

## 5. Reproduce the parameter experiments

The calibration suite uses nginx, wrk, and xz. Prepare a fixed HTTP file and compression corpus from an unmodified Linux Git revision (the inputs are not required for the final SQLite/GCC benchmark):

```bash
git -C "$LINUX_TREE" archive --format=tar HEAD tools/sched_ext > corpus.tar
git -C "$LINUX_TREE" show HEAD:Documentation/scheduler/sched-ext.rst > page.txt
sha256sum corpus.tar page.txt
```

If the source tree is not a Git checkout, use equivalent real input files instead. The recorded input sizes and hashes are in `results/burst/manifest.json`; different inputs may produce different numerical results.

Keep the published `parameters.json` intact. Create a separate calibration configuration starting from the original provisional defaults:

```bash
cat > calibration.json <<'JSON'
{"burst_us":3000,"confirm":3,"window_us":20000,"faults":128,"boost_us":500,"memory":true}
JSON
```

The following commands reproduce the sequential sweeps. Edit only the indicated parameter in `calibration.json` after each experiment to reproduce the recorded parameter selection. The original runs used three repetitions, two scenarios per candidate, 20 seconds per trial, and seed 42. CPU 1 runs the contending workloads and CPU 0 runs the client/controller.

```bash
sudo python3 test_burst.py --scheduler "$SCX_BIN" --params calibration.json \
    --http-file page.txt --corpus corpus.tar --cpu 1 --client-cpu 0 \
    --out results/reproduction_burst
python3 plot_burst.py results/reproduction_burst --out analysis/reproduction_burst
# Set burst_us to 4000 in calibration.json before continuing.

sudo python3 test_confirm.py --scheduler "$SCX_BIN" --params calibration.json \
    --http-file page.txt --corpus corpus.tar --cpu 1 --client-cpu 0 \
    --out results/reproduction_confirm
python3 plot_confirm.py results/reproduction_confirm --out analysis/reproduction_confirm
# Set confirm to 3 in calibration.json.

sudo python3 test_faults.py --scheduler "$SCX_BIN" --params calibration.json \
    --http-file page.txt --corpus corpus.tar --cpu 1 --client-cpu 0 \
    --out results/reproduction_faults
python3 plot_faults.py results/reproduction_faults --out analysis/reproduction_faults
# Set faults to 1024 in calibration.json.

sudo python3 test_boost.py --scheduler "$SCX_BIN" --params calibration.json \
    --http-file page.txt --corpus corpus.tar --cpu 1 --client-cpu 0 \
    --out results/reproduction_boost
python3 plot_boost.py results/reproduction_boost --out analysis/reproduction_boost
# Set boost_us to 4000 in calibration.json.
```

Raw trials and configuration manifests are saved in `results/`; the plotting scripts generate summary CSVs and PNG/PDF graphs in `analysis/`. These parameters are workload-dependent empirical choices, not universally optimal values.

## 6. Reproduce the final comparison

Use the frozen `parameters.json` from the repository, not the provisional calibration configuration. Ensure sched_ext is disabled first. The runner switches automatically between EEVDF, stock `scx_simple` in weighted-vtime mode, and `scx_phase`.

```bash
python3 -m unittest test_benchmark -v
sudo python3 benchmark.py --phase "$SCX_BIN" --simple "$SIMPLE_BIN" \
    --params parameters.json --cpu 1 --control-cpu 0 \
    --out results/reproduction_benchmark
python3 plot_benchmark.py results/reproduction_benchmark \
    --out analysis/reproduction_benchmark
```

This runs 18 trials (three schedulers × two scenarios × three repetitions), each with a 3-second warmup and 20-second measurement. The workloads are local SQLite indexed requests competing with GCC compilation or SQLite analytical queries. SQLite data is generated locally; no database server or external dataset is needed. See the output `summary.csv`, `comparison.csv`, and the `compile/` and `analytics/` graph directories. The reported baseline measurements remain untouched.

All runners require fresh output directories. If plotting cannot read root-owned results, restore ownership of the new results directory using `sudo chown -R "$(id -u):$(id -g)" PATH_TO_NEW_RESULTS`. Performance may vary with hardware, kernel, VM activity, input files and toolchain. The benchmark measures the complete scheduling policy, not the isolated benefit of any one mechanism.

