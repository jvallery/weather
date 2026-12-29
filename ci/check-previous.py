# SPDX-License-Identifier: MIT
"""Compare the web build input with the deployment before this pull request.

scripts/license_inventory.py --update loads these functions to set the value that check() requires.
"""
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PREVIOUS = re.compile(r"^FROM (\S+) AS previous$", re.M)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True)


def web_inputs_differ(*revisions):
    """Whether an input of the web image differs: between two revisions, or one and the working tree."""
    row, = [line for line in (ROOT / "ci/images.tsv").read_text().splitlines()
            if line.startswith("weather-web\t")]
    paths = row.split("\t")[3].split()
    return bool(git("diff", "--no-renames", "--name-only", *revisions, "--", *paths))


def web_image(revision):
    """The web image that this revision deploys."""
    images = yaml.safe_load(git("show", f"{revision}:deploy/k8s/kustomization.yaml"))["images"]
    web, = [image for image in images if image["name"] == "weather-web"]
    return f'{web["newName"]}@{web["digest"]}'


def check():
    if not web_inputs_differ("HEAD^1", "HEAD"):
        return
    image = web_image("HEAD^1")
    previous, = PREVIOUS.findall((ROOT / "Dockerfile.web").read_text())
    if previous != image:
        raise SystemExit(f'Update Dockerfile.web previous to the base web pin {image.partition("@")[2]}')


if __name__ == "__main__":
    check()
