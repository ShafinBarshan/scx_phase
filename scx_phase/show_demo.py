import csv
from collections import Counter

names = {
    0: "UNKNOWN",
    1: "INTERACTIVE",
    2: "COMPUTE",
    3: "MEMORY"
}

with open("demo/events.csv") as f:
    events = list(csv.DictReader(f))

with open("demo/phases.csv") as f:
    phases = list(csv.DictReader(f))

print("\n=== CLASSIFICATION RESULTS ===\n")

for p in phases:
    start = int(p["start_ns"])
    end = int(p["end_ns"])

    observations = [
        int(e["phase"]) for e in events
        if start <= int(e["time_ns"]) < end
    ]

    expected = names[int(p["expected"])]

    if observations:
        predicted = names[
            Counter(observations).most_common(1)[0][0]
        ]
    else:
        predicted = "NO DATA"

    print(f'{p["kind"]:15} '
          f'Expected: {expected:12} '
          f'Dominant: {predicted}')

print("\n=== TIME SLICE GRANTS ===\n")

grants = Counter(
    (names[int(e["phase"])],
     int(e["granted_slice_ns"]) / 1000000)
    for e in events
    if int(e["granted_slice_ns"]) > 0
)

for (phase, duration), count in grants.items():
    print(f"{phase:12}: {duration:.0f} ms "
          f"({count} grants)")

print("\n=== VIRTUAL-TIME BOOSTS ===\n")

boosts = Counter(
    names[int(e["phase"])]
    for e in events
    if int(e["boosted"]) == 1
)

for phase, count in boosts.items():
    print(f"{phase:12}: {count} boosts")
