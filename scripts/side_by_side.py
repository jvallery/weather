# SPDX-License-Identifier: MIT
"""Run shell commands at the same time, one for each argument, and every one to its end.

The output of a command comes in one piece when it ends. The last lines name those that failed.
"""

import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed


def run(command: str) -> tuple[str, int, float, bytes]:
    start = time.monotonic()
    # A file, because a pipe stays open for as long as a server that the command started.
    with tempfile.TemporaryFile() as output:
        code = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", command],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            check=False,
        ).returncode
        output.seek(0)
        return command, code, time.monotonic() - start, output.read()


commands = sys.argv[1:]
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
