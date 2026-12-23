# SPDX-License-Identifier: MIT
"""Temporary: run a command and print what it cost (removed before the merge)."""

import subprocess
import sys
import time
from pathlib import Path

GROUP = Path("/sys/fs/cgroup")


def table(name: str) -> dict[str, int]:
    pairs = (line.split() for line in (GROUP / name).read_text().splitlines())
    return {key: int(value) for key, value in pairs}


def processes() -> list[tuple[int, str]]:
    found = []
    for directory in Path("/proc").glob("[0-9]*"):
        try:
            status = (directory / "status").read_text()
            command = (directory / "cmdline").read_bytes().replace(b"\0", b" ").decode()[:150]
        except OSError:
            continue
        anon = next((x.split()[1] for x in status.splitlines() if x.startswith("RssAnon")), "0")
        found.append((int(anon) // 1024, command))
    return sorted(found, reverse=True)[:16]


start = time.monotonic()
before = table("cpu.stat")
child = subprocess.Popen(sys.argv[1:])
most, at, seen = 0, 0.0, []
while True:
    try:
        code = child.wait(1)
        break
    except subprocess.TimeoutExpired:
        anon = table("memory.stat")["anon"]
        if anon > most * 1.02:
            most, at, seen = anon, time.monotonic() - start, processes()
after = table("cpu.stat")
memory = table("memory.stat")
print(f"MEASURE command {time.monotonic() - start:.0f} s")
print(f"MEASURE cpu {(after['usage_usec'] - before['usage_usec']) / 1e6:.0f} s", end=" ")
print(f"container {after['usage_usec'] / 1e6:.0f} s user {after['user_usec'] / 1e6:.0f}", end=" ")
print(f"system {after['system_usec'] / 1e6:.0f}", end=" ")
print(f"throttled {after.get('throttled_usec', 0) / 1e6:.0f} s in {after.get('nr_throttled', 0)}")
peak = int((GROUP / "memory.peak").read_text()) >> 20
print(f"MEASURE memory.peak {peak} MiB, most anon {most >> 20} MiB after {at:.0f} s")
print("MEASURE now", {k: v >> 20 for k, v in memory.items() if k in {"anon", "file", "shmem"}})
for size, command in seen:
    print(f"MEASURE at the peak {size:5d} MiB {command}")
sys.exit(code)
