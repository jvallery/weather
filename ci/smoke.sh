#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# A no-push Kaniko stage inherits the pin's filesystem, user, workdir and environment.
set -euo pipefail
service=${1:?app or web}
[[ "$service" == app || "$service" == web ]]
if [[ "$GITHUB_EVENT_NAME" == pull_request ]] &&
   git diff --quiet HEAD^1 HEAD -- deploy/k8s/kustomization.yaml ci/smoke* .github/workflows/ci.yml; then
  echo "No release pin or smoke check change"
  exit 0
fi
context=$(mktemp -d ci/smoke.XXXXXXXX)
trap 'rm -rf "$context"' EXIT
cp ci/smoke-service.sh "$context/"
python3 - "$service" "$context" <<'PY'
import json
import re
import sys
from pathlib import Path

service, directory = sys.argv[1:]
context = Path(directory)
name = f"weather-{service}"
# The build runner has only the standard library. Require the pin writer's exact layout.
repository = f"registry.vallery.net/jvallery/{name}"
digest, = re.findall(
    rf"^- name: {name}\n  newName: {re.escape(repository)}\n  digest: (sha256:[a-f0-9]{{64}})$",
    Path("deploy/k8s/kustomization.yaml").read_text(), re.M,
)
image = f"{repository}@{digest}"
print(f"Smoke testing {image}")
recipe = [f"FROM {image}", "COPY smoke-service.sh /smoke-service.sh"]
if service == "app":
    # Kaniko excludes /var/run from snapshots. Create the synthetic mount in
    # place, then switch back to the deployed user before starting the service.
    recipe.extend([
        "USER 0",
        "RUN mkdir -p /var/run/weather-api-cursor && "
        "printf '%032d' 0 > /var/run/weather-api-cursor/CURSOR_HMAC_KEY",
        "USER 10001:10001",
    ])
    command = ["weather", "api"]
else:
    command = ["docker-entrypoint.sh", "node", "server.mjs"]
recipe.append("RUN " + json.dumps(["/bin/sh", "/smoke-service.sh", service, *command]))
(context / "Dockerfile").write_text("\n".join(recipe) + "\n")
PY
"$ESTATE_CI/image-build.sh" --image "jvallery/weather-$service-smoke" \
  --dockerfile "$context/Dockerfile" --context "$context"
