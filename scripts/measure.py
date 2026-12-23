# SPDX-License-Identifier: MIT
# ruff: noqa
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


spent: dict[tuple[str, str], tuple[str, float, float]] = {}


def label(command: str) -> str:
    """A process by what it is: the program and the first arguments that are no paths of Node."""
    words = [w.rsplit("/", 1)[-1] for w in command.split()]
    keep = [w for w in words[:9] if w and not w.startswith("-psn") and "=" not in w]
    if words and words[0].startswith(("firefox", "chrome-headless", "chrome")):
        kind = next(
            (
                w
                for w in words
                if w.startswith("--type=") or w in {"tab", "socket", "rdd", "utility", "gpu"}
            ),
            "main",
        )
        return f"{words[0]} {kind}"
    if words and words[0] == "postgres:":
        return "postgres"
    return " ".join(keep[:3])[:70]


def account() -> None:
    for directory in Path("/proc").glob("[0-9]*"):
        try:
            stat = (directory / "stat").read_text().rsplit(")", 1)[1].split()
            command = (directory / "cmdline").read_bytes().replace(b"\0", b" ").decode()[:4000]
        except OSError, IndexError:
            continue
        own, children = (int(stat[11]) + int(stat[12])) / 100, (int(stat[13]) + int(stat[14])) / 100
        spent[(directory.name, stat[19])] = (label(command), own, children)


start = time.monotonic()
before = table("cpu.stat")
child = subprocess.Popen(sys.argv[1:])
most, at, seen, detail = 0, 0.0, [], {}
while True:
    try:
        code = child.wait(1)
        break
    except subprocess.TimeoutExpired:
        now = table("memory.stat")
        anon = now["anon"]
        account()
        ticks = len(line) if (line := getattr(sys, "ticks", None)) else 0
        if ticks == 0 or time.monotonic() - start > ticks * 5:
            sys.ticks = [
                *(line or []),
                (
                    round(time.monotonic() - start),
                    anon >> 20,
                    now["file"] >> 20,
                    now.get("kernel", 0) >> 20,
                    round((table("cpu.stat")["usage_usec"] - before["usage_usec"]) / 1e6),
                ),
            ]
        if anon > most * 1.02:
            most, at, seen = anon, time.monotonic() - start, processes()
            detail = {k: v >> 20 for k, v in now.items() if v >> 20 >= 8 and not k.startswith(("pg", "work", "thp"))}
after = table("cpu.stat")
memory = table("memory.stat")
print(f"MEASURE command {time.monotonic() - start:.0f} s")
print(f"MEASURE cpu {(after['usage_usec'] - before['usage_usec']) / 1e6:.0f} s", end=" ")
print(f"container {after['usage_usec'] / 1e6:.0f} s user {after['user_usec'] / 1e6:.0f}", end=" ")
print(f"system {after['system_usec'] / 1e6:.0f}", end=" ")
print(f"throttled {after.get('throttled_usec', 0) / 1e6:.0f} s in {after.get('nr_throttled', 0)}")
peak = int((GROUP / "memory.peak").read_text()) >> 20
print(f"MEASURE memory.peak {peak} MiB, most anon {most >> 20} MiB after {at:.0f} s")
print("MEASURE detail at the peak", detail)
print("MEASURE now", {k: v >> 20 for k, v in memory.items() if k in {"anon", "file", "shmem"}})
print(
    "MEASURE seconds:anon/file/kernel/cpu",
    " ".join(f"{a}:{b}/{c}/{d}/{e}" for a, b, c, d, e in getattr(sys, "ticks", [])),
)
sums: dict[str, list[float]] = {}
for name, own, children in spent.values():
    row = sums.setdefault(name, [0, 0, 0])
    row[0] += own
    row[1] += children
    row[2] += 1
for name, (own, children, count) in sorted(sums.items(), key=lambda x: -x[1][0] - x[1][1])[:26]:
    print(f"MEASURE spent {own:6.1f} s, ended children {children:6.1f} s, {count:3.0f} of {name}")
for size, command in seen:
    print(f"MEASURE at the peak {size:5d} MiB {command}")
sys.stdout.flush()
subprocess.run(
    [
        "bash",
        "-c",
        "df -h . /tmp ~ | cat; pnpm store path; du -smx web/node_modules $(pnpm store path) /tmp/* 2>/dev/null; true",
    ]
)
sys.exit(code)
