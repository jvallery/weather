# SPDX-License-Identifier: MIT
"""Run shell commands at the same time and every one to its end.

    side_by_side.py <minutes> <command>...

The output of a command comes in one piece when it ends. The last lines name those that failed.
A CI job that runs out of time would show nothing of a command that hangs. So in CI a command that
needs more than <minutes> is stopped and fails; give it fewer than its job has.
"""

import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

minutes, *commands = sys.argv[1:]
in_ci = os.environ.get("WEATHER_CI_IN_CLUSTER") == "1"
limit = ["timeout", "--kill-after=30", f"{minutes}m"] if in_ci else []


def run(command: str) -> tuple[str, int, float, bytes]:
    start = time.monotonic()
    # A file, because a pipe stays open for as long as a server that the command started.
    with tempfile.TemporaryFile() as output:
        code = subprocess.run(
            [*limit, "bash", "-euo", "pipefail", "-c", command],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            check=False,
        ).returncode
        output.seek(0)
        return command, code, time.monotonic() - start, output.read()


print("=== side by side:", *commands, sep="\n    ", flush=True)
failed = []
with ThreadPoolExecutor(len(commands)) as pool:
    for future in as_completed([pool.submit(run, command) for command in commands]):
        command, code, seconds, output = future.result()
        verdict = f"FAILED ({code})" if code else "ok"
        print(f"=== {verdict} after {seconds:.0f} s: {command}", flush=True)
        sys.stdout.buffer.write(output)
        sys.stdout.flush()
        if code:
            failed.append(command)
if failed:
    sys.exit("\n".join(["", *(f"FAILED: {command}" for command in failed)]))
