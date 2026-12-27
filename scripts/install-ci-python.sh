#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Same interpreter in the toolbox and on runners still using its predecessor.
set -euo pipefail
dest=${1:?installation directory}
archive=$(mktemp)
trap 'rm -f "$archive"' EXIT
curl -fsSL --retry 3 -o "$archive" https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.14.11%2B20261215-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
echo "af8720bd1e0d71d84f3da6cbf0d8ac93fc1bc381e868f173c880a3f134bd0b19  $archive" | sha256sum -c -
mkdir "$dest"
tar -xzf "$archive" --strip-components=1 -C "$dest"
# Only uv installs packages in CI.
rm -rf "$dest"/lib/python3.14/site-packages/pip{,-*.dist-info}
rm -f "$dest"/bin/pip{,3,3.14}
"$dest/bin/python3" --version
