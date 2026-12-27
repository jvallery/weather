# SPDX-License-Identifier: MIT
"""Temporary paired diagnostic; only numeric measurements and test names are logged."""
import json
import os
from pathlib import Path
import resource
import signal
import statistics
import subprocess
import tempfile


def counters():
    result = {}
    for name in ("cpu.max", "cpu.stat"):
        path = Path("/sys/fs/cgroup") / name
        result[name] = path.read_text().strip() if path.exists() else "unavailable"
    path = Path("/proc/pressure/cpu")
    result["pressure"] = path.read_text().strip() if path.exists() else "unavailable"
    return result


os.chdir("web")
files = [Path("app/components/linked-playback.test.tsx"), Path("app/routes/history-offers.test.tsx")]
fixed = {path: path.read_bytes() for path in files}
baseline = {path: subprocess.check_output(["git", "show", f"cca2dfc389116a31a90135aa6712a021bc0d6da1:web/{path}"]) for path in files}
cpu = min(os.sched_getaffinity(0))
os.sched_setaffinity(0, {cpu})
records = []
children = []


def stop(*_):
    for child in children:
        child.terminate()
    for child in children:
        child.wait()
    children.clear()


signal.signal(signal.SIGTERM, lambda *_: (stop(), exit(1)))
try:
    for loaded in (False, True):
        if loaded:
            for _ in range(3):
                children.append(subprocess.Popen(["python3", "-c", "while True: pass"]))
        for round_number in range(5):
            for variant in (("baseline", "fixed") if round_number % 2 == 0 else ("fixed", "baseline")):
                for path, data in (baseline if variant == "baseline" else fixed).items():
                    path.write_bytes(data)
                env = os.environ.copy()
                env["NODE_OPTIONS"] = "--max-semi-space-size=1"
                with tempfile.TemporaryDirectory() as tmp:
                    report = Path(tmp) / "results.json"
                    before = counters()
                    result = subprocess.run([
                        "node", "node_modules/vitest/vitest.mjs", "run",
                        "app/components/linked-playback.test.tsx", "app/routes/history-offers.test.tsx",
                        "--reporter=json", f"--outputFile={report}",
                    ], env=env, capture_output=True, timeout=100)
                    print(json.dumps({"loaded": loaded, "round": round_number, "variant": variant,
                                      "exit": result.returncode, "before": before, "after": counters(),
                                      "maxrss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss}), flush=True)
                    if not report.exists():
                        raise RuntimeError("No test report")
                    for suite in json.loads(report.read_text())["testResults"]:
                        for test in suite["assertionResults"]:
                            record = {"loaded": loaded, "variant": variant, "name": test["fullName"],
                                      "status": test["status"], "ms": test["duration"],
                                      "timeout": any("timed out" in message for message in test.get("failureMessages", []))}
                            records.append(record)
                            print(json.dumps(record), flush=True)
        stop()
finally:
    stop()
    for path, data in fixed.items():
        path.write_bytes(data)
for loaded, variant, name in sorted({(r["loaded"], r["variant"], r["name"]) for r in records}):
    rows = [r for r in records if (r["loaded"], r["variant"], r["name"]) == (loaded, variant, name)]
    print(json.dumps({"loaded": loaded, "variant": variant, "name": name,
                      "median_ms": statistics.median(r["ms"] for r in rows),
                      "max_ms": max(r["ms"] for r in rows),
                      "failures": sum(r["status"] != "passed" for r in rows)}), flush=True)
