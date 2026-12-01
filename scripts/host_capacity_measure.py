#!/usr/bin/env python3
"""Read-only macOS capacity sample. Parsers and policy are pure; no vendor CLIs."""
import argparse
import datetime
import json
import math
from pathlib import Path
import re
import subprocess

GIB = 1024 ** 3


def parse_hardware(text):
    values = text.split()
    if len(values) != 2:
        raise ValueError("invalid_hardware")
    memory, cpus = map(int, values)
    if memory <= 0 or cpus <= 0:
        raise ValueError("invalid_hardware")
    return memory, cpus


def parse_ps(text):
    rows = []
    for line in text.splitlines():
        fields = line.strip().split(None, 2)
        if not fields or fields[0] == "PID":
            continue
        if len(fields) != 3:
            raise ValueError("invalid_ps")
        pid, rss = map(int, fields[:2])
        if pid <= 0 or rss < 0:
            raise ValueError("invalid_ps")
        rows.append((pid, rss * 1024, fields[2]))
    return rows


def parse_cwd(text):
    return next((line[1:] for line in text.splitlines() if line.startswith("n")), None)


def parse_swap(text):
    match = re.search(r"used\s*=\s*([0-9.]+)([KMGT])", text)
    if not match:
        raise ValueError("invalid_swap")
    return int(float(match[1]) * 1024 ** ("KMGT".index(match[2]) + 1))


def classify(rows, cwd_by_pid, tasks_root):
    roles = {key: {"count": 0, "rss_bytes": 0} for key in
             ("bridges", "provider_codex", "children", "python", "other")}
    active = str(Path(tasks_root).resolve() / "active") + "/"
    for pid, rss, command in rows:
        cwd = cwd_by_pid.get(pid) or ""
        parts = Path(cwd).parts
        name = Path(command).name.lower()
        if "claude" in name and any(p.startswith("cortados-bridge-") for p in parts):
            role = "bridges"
        elif "codex" in name and any(p.startswith("cortados-codex-") for p in parts):
            role = "provider_codex"
        elif cwd.startswith(active):
            role = "children"
        elif "python" in name:
            role = "python"
        else:
            role = "other"
        roles[role]["count"] += 1
        roles[role]["rss_bytes"] += rss
    return roles


def propose(memory, cpus, roles):
    # Owner D5: macOS base 2 GiB + rounded provider/bridge/Python RSS.
    provider = sum(roles[key]["rss_bytes"] for key in ("bridges", "provider_codex", "python"))
    reserve = 2 * GIB + math.ceil(provider / GIB) * GIB
    vm = max(0, memory - reserve)
    return {"reserve_bytes": reserve, "vm_bytes": vm, "vm_cpus": max(0, cpus - 1),
            "max_containers": {"claude": vm // (768 * 1024**2),
                               "stack_claude": vm // (1536 * 1024**2)},
            "note": "Memory-only upper bounds, not admission settings; leave VM overhead and measure pilot."}


def _read(argv):
    return subprocess.check_output(argv, text=True, stderr=subprocess.PIPE)


def measure(tasks_root):
    memory, cpus = parse_hardware(_read(["sysctl", "-n", "hw.memsize", "hw.ncpu"]))
    rows = parse_ps(_read(["ps", "-axo", "pid,rss,comm"]))
    cwd = {}
    unavailable = 0
    for pid, _, _ in rows:
        try:
            cwd[pid] = parse_cwd(_read(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"]))
            unavailable += cwd[pid] is None
        except subprocess.CalledProcessError:
            unavailable += 1
    roles = classify(rows, cwd, tasks_root)
    return {"as_of": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "total_memory_bytes": memory, "total_cpus": cpus,
            "rss_by_role": roles, "cwd_unavailable_count": unavailable,
            "swap_used_bytes": parse_swap(_read(["sysctl", "vm.swapusage"])),
            "proposal": propose(memory, cpus, roles),
            "caveats": "RSS is not unique physical memory; inaccessible/exited cwd processes may be misclassified. Wired memory is included only in the base allowance."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks-root", default=str(Path.home() / "CortadOS"))
    args = parser.parse_args()
    print(json.dumps(measure(args.tasks_root), indent=2))


if __name__ == "__main__":
    main()
