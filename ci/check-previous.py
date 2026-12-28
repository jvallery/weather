# SPDX-License-Identifier: MIT
"""Compare the web build input with the deployment before this pull request."""
import re
import subprocess
from pathlib import Path

import yaml


def git(*args):
    return subprocess.check_output(["git", *args], text=True)


def check():
    row, = [line for line in Path("ci/images.tsv").read_text().splitlines()
            if line.startswith("weather-web\t")]
    paths = row.split("\t")[3].split()
    if not git("diff", "--no-renames", "--name-only", "HEAD^1", "HEAD", "--", *paths):
        return
    images = yaml.safe_load(git("show", "HEAD^1:deploy/k8s/kustomization.yaml"))["images"]
    web, = [image for image in images if image["name"] == "weather-web"]
    previous, = re.findall(r"^FROM (\S+) AS previous$", Path("Dockerfile.web").read_text(), re.M)
    if previous != f'{web["newName"]}@{web["digest"]}':
        raise SystemExit(f'Update Dockerfile.web previous to the base web pin {web["digest"]}')


if __name__ == "__main__":
    check()
