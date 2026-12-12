#!/usr/bin/env python3
"""Install the three scheduler sources into an existing Linux tools/sched_ext."""
import argparse
from datetime import datetime
import os
from pathlib import Path
import re
import shutil

ROOT = Path(__file__).resolve().parent
p = argparse.ArgumentParser(description=__doc__)
p.add_argument("linux_tree", type=Path)
args = p.parse_args()
destination = args.linux_tree.expanduser().resolve() / "tools/sched_ext"
makefile = destination / "Makefile"
if not makefile.is_file():
    p.error("Expected LINUX_TREE/tools/sched_ext/Makefile")
text = makefile.read_text()
if not re.search(r"^c-sched-targets\s*[:+?]?=", text, re.M):
    p.error("Unrecognized Makefile; add the target manually using the README")
if ROOT.resolve() == destination.resolve():
    p.error("Unpack the lab separately from tools/sched_ext before installing")
backup = destination / ("phase_backup_" + datetime.now().strftime("%Y%m%d_%H%M%S") + f"_{os.getpid()}")
backup.mkdir()
for name in ("scx_phase.c", "scx_phase.bpf.c", "scx_phase.h", "Makefile"):
    existing = destination / name
    if existing.exists():
        shutil.copy2(existing, backup / name)
# Place the target on its defining line, before Makefile target expansion.
match = re.search(r"^(c-sched-targets\s*[:+?]?=)((?:[^\n]*\\\n)*[^\n]*)", text, re.M)
if "scx_phase" not in match.group(2).split():
    text = text[:match.start()] + match.group(1) + " scx_phase" + match.group(2) + text[match.end():]
marker = "# scx_phase shared-header dependencies"
if marker not in text:
    text += "\n" + marker + "\n$(SCXOBJ_DIR)/scx_phase.bpf.o: scx_phase.h\n$(BINDIR)/scx_phase: scx_phase.h\n"
for name in ("scx_phase.c", "scx_phase.bpf.c", "scx_phase.h"):
    shutil.copyfile(ROOT / name, destination / name)
makefile.write_text(text)
print(f"Installed sources into {destination}")
print(f"Previous files backed up in {backup}")
print(f"Build with: make -C {destination} -j4 scx_phase")
